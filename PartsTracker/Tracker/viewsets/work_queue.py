"""Work-queue aggregate — the keystone endpoint the operator home is built on.

Serves ranked WO × step rows to UP NEXT / THEN and (later) the shop queue page.
Grain: one row per (WorkOrder, Step) with open StepExecutions, with distinct-
parts qty_ready + aging + a is_held flag. Ranked priority → due → aging, after the
asker's own in-progress work (qty_mine); work someone else has in hand is left out.

Readiness = 'blocked' when no waiting piece can start — the start gate's floor
refusals: a hold, an ended deviation, the machine down or past calibration, a tool at
its life limit, or every waiting part held / quarantined / life-limited — with
`blocked_reason`; 'waiting_fpi' at an unbought first piece; else 'ready'. Upstream-
done is implicit for open executions.
"""
from datetime import timedelta

from django.db.models import Count, Exists, Min, OuterRef, Q
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets

from Tracker.models import part_status_meaning as status_meaning
from rest_framework.response import Response

from Tracker.models import (
    BatchExecution, Parts, ScheduledTask, ScheduleResult, StepExecution, WorkOrder, WorkOrderHold,
)
from Tracker.serializers.work_queue import WorkQueueRowSerializer
from Tracker.viewsets.base import TenantScopedMixin


class WorkQueueViewSet(TenantScopedMixin, viewsets.GenericViewSet):
    """Ranked ready-or-blocked work rows on the floor.

    Read-only; permissioned on `view_workorder` (already granted broadly — the
    row is a view onto WorkOrder work, not a first-class model). Filters:
      - `readiness=ready|blocked` (default: both, blocked sunk last)
      - `wo=<uuid>` — rows for a single WO
      - `machine=<uuid>` / `machine__in=<csv>` — station pull: only rows the live
        schedule assigned to that machine (unscheduled rows drop out)
      - `search=<term>` — matches WO ERP id or step name
      - standard `?limit=&offset=` pagination
    """

    serializer_class = WorkQueueRowSerializer
    # queryset drives TenantModelPermissions' perm derivation (view_{model});
    # WorkOrder is the natural gate (broad grant). The actual rows are computed
    # by _rows() below — no queryset filtering paths from DRF are used.
    queryset = WorkOrder.unscoped.none()
    # Additive gate: `view_workorder` alone also belongs to customer-portal
    # accounts, whose WO visibility is relationship-filtered (for_user) — but
    # _rows() computes tenant-wide floor rows with no row scoping. `view_steps`
    # is staff-wide and absent from the Customer preset, keeping the floor
    # queue an internal surface.
    action_permissions = {'list': ['view_steps']}

    def _scheduled_meta(self):
        """Map (work_order_id, step_id) -> {start, machine_id, machine_name} on the live
        committed schedule — the earliest planned start for the cohort and the machine that
        start is assigned to (so the floor sees *which machine* to run it on). Empty when
        there is no active schedule, so the queue falls back to the heuristic order. Bulk
        read outside a request path uses `.unscoped` with an explicit tenant filter."""
        tenant = self.tenant
        active = (
            ScheduleResult.unscoped
            .filter(tenant=tenant, is_active=True, is_draft=False)
            .order_by("-created_at").first()
        )
        if active is None:
            return {}
        meta: dict = {}
        # Ordered by start_time, so the first row seen per (WO, step) is the earliest —
        # its machine is the representative one to label (a cohort normally runs together).
        for r in (
            ScheduledTask.unscoped
            .filter(tenant=tenant, schedule=active, part__isnull=False)
            .values("part__work_order_id", "step_id", "start_time",
                    "machine_id", "machine__name")
            .order_by("start_time")
        ):
            key = (r["part__work_order_id"], r["step_id"])
            if key not in meta:
                meta[key] = {
                    "start": r["start_time"],
                    "machine_id": r["machine_id"],
                    "machine_name": r["machine__name"],
                }
        # A stale plan's machine isn't what a start runs on: the gate falls back to the
        # step's authored machine (parts.authored_machine), so the queue names that one
        # too (scheduling review 2026-11-13). Its order still guides the queue.
        if active.is_stale:
            from Tracker.services.mes.parts import authored_machine
            by_step: dict = {}
            for (wo_id, step_id), m in meta.items():
                if step_id not in by_step:
                    by_step[step_id] = authored_machine(step_id)
                fallback = by_step[step_id]
                m["machine_id"] = fallback.id if fallback is not None else None
                m["machine_name"] = fallback.name if fallback is not None else None
        return meta

    def _apply_my_quarantine(self, rows) -> None:
        """On my own in-progress pieces: which are held by quarantine (and the
        dispositions deciding them), and which QA has cleared since I started them —
        use as is, or not a nonconformance — so I come back and complete them (user
        ruling 2026-11-17). Read from the parts and their dispositions; nothing is sent."""
        from Tracker.models import QuarantineDisposition
        for row in rows:
            row["mine_held_dispositions"] = []
            row["qty_mine_held"] = 0
            row["qty_mine_cleared"] = 0
        mine = [row for row in rows if row["qty_mine"]]
        if not mine:
            return
        me = getattr(self.request.user, "pk", None)
        visits = list(StepExecution.unscoped.filter(  # tenant-safe: explicit tenant filter
            tenant=self.tenant, status="IN_PROGRESS", assigned_to_id=me, exited_at__isnull=True,
            part__isnull=False, part__work_order_id__in={r["work_order"] for r in mine},
            step_id__in={r["step"] for r in mine},
        ).select_related("part"))
        if not visits:
            return
        from Tracker.services.qms.nonconformance import nonconformance_hold, undecided_disposition
        decided_since = {}
        for d in (QuarantineDisposition.unscoped  # tenant-safe: explicit tenant filter
                  .filter(tenant=self.tenant, archived=False,
                          part_id__in={v.part_id for v in visits},
                          disposition_type__in=["USE_AS_IS", "NOT_NONCONFORMANCE"],
                          decision_authorized_at__isnull=False)
                  .values("part_id", "decision_authorized_at")):
            decided_since.setdefault(d["part_id"], []).append(d["decision_authorized_at"])
        by_key = {(r["work_order"], r["step"]): r for r in mine}
        for v in visits:
            row = by_key.get((v.part.work_order_id, v.step_id))
            if row is None:
                continue
            # Held: the one question the release gates ask.
            if nonconformance_hold(v.part):
                row["qty_mine_held"] += 1
                open_one = undecided_disposition(v.part)
                if open_one is not None:
                    row["mine_held_dispositions"].append(open_one.disposition_number)
            elif v.started_at and any(at >= v.started_at
                                      for at in decided_since.get(v.part_id, [])):
                row["qty_mine_cleared"] += 1

    def _apply_first_piece(self, rows) -> None:
        """At a first-piece step whose first piece isn't bought off, only its N pieces
        may start: the row reports what can start (`qty_startable`) instead of promising
        the whole lot, and `waiting_fpi` when none can (user decision 2026-11-11). The
        context is now's shift, or the row's scheduled machine; with no machine known
        on a Per Equipment step the row promises nothing it can't tell."""
        from Tracker.models import FPIStatus, Steps
        from Tracker.services.qms.first_piece import quantity
        from Tracker.services.qms.fpi_scope import PER_EQUIPMENT, context_for, records_for
        step_ids = {r["step"] for r in rows}
        steps = {s.id: s for s in Steps.unscoped.filter(  # tenant-safe: ids from the tenant's own rows
            tenant=self.tenant, id__in=step_ids).prefetch_related("requirements")}
        orders = {wo.id: wo for wo in WorkOrder.unscoped.filter(  # tenant-safe: explicit tenant filter
            tenant=self.tenant, id__in={r["work_order"] for r in rows})}
        now = timezone.now()
        for row in rows:
            row["qty_startable"] = row["qty_ready"]
            step, wo = steps.get(row["step"]), orders.get(row["work_order"])
            if step is None or wo is None or not step.has_gate("first_piece") or row["is_held"]:
                continue
            if step.fpi_scope == PER_EQUIPMENT and not row["machine"]:
                # Machine not known yet: at most a first piece's worth can start on
                # whichever machine it lands on — never the whole lot.
                row["qty_startable"] = min(row["qty_ready"], quantity(step))
                continue
            machine = None
            if step.fpi_scope == PER_EQUIPMENT:
                from Tracker.models import Equipments
                machine = Equipments.unscoped.filter(tenant=self.tenant, id=row["machine"]).first()  # tenant-safe: explicit tenant filter
            ctx = context_for(step, wo, equipment=machine, at=now)
            records = records_for(step, wo, ctx)
            if records.filter(status__in=[FPIStatus.PASSED, FPIStatus.WAIVED]).exists():
                continue
            run = records.filter(status=FPIStatus.PENDING).first()
            # Places taken by pieces already STARTED: a piece named but not started yet
            # is among the ready parts, and it may still start.
            started = (StepExecution.unscoped.filter(  # tenant-safe: explicit tenant filter
                tenant=self.tenant, step=step, part__in=run.first_piece_parts.all(),
                status__in=["IN_PROGRESS", "COMPLETED"]).values("part").distinct().count()
                if run else 0)
            row["qty_startable"] = max(0, min(row["qty_ready"], quantity(step) - started))
            # Your own first piece in progress leads Up next; the row isn't "waiting".
            if row["qty_startable"] == 0 and row["qty_ready"] > 0 and not row.get("qty_mine"):
                row["readiness"] = "waiting_fpi"

    def _apply_blockers(self, rows) -> None:
        """A row nobody can start is blocked, and says why — the floor refusals a start
        would meet (scheduling review 2026-11-13): the work order held (set already),
        its deviation ended, the step's machine down or past calibration, a tool it
        needs at its life limit, or every waiting part on hold, quarantined or at its
        life limit. Your own in-progress work isn't blocked by them: it's resumed, not
        started."""
        from Tracker.models import Steps
        from Tracker.services.change_control.temporary import refusal as deviation_refusal
        from Tracker.services.life_tracking.tool_life import start_refusals
        from Tracker.services.mes.gates import machine_refusal
        from Tracker.models import Equipments
        from Tracker.services.mes.parts import authored_machine
        steps = {s.id: s for s in Steps.unscoped.filter(  # tenant-safe: ids from the tenant's own rows
            tenant=self.tenant, id__in={r["step"] for r in rows})}
        orders = {wo.id: wo for wo in WorkOrder.unscoped.filter(  # tenant-safe: explicit tenant filter
            tenant=self.tenant, id__in={r["work_order"] for r in rows}).select_related("process")}
        machines: dict = {}
        tools: dict = {}
        for row in rows:
            if row["readiness"] == "blocked" or row["qty_mine"]:
                continue
            step, wo = steps.get(row["step"]), orders.get(row["work_order"])
            reason = deviation_refusal(wo) if wo is not None else None
            if reason is None and step is not None:
                key = row["machine"] or ("authored", step.id)
                if key not in machines:
                    m = (Equipments.unscoped.filter(tenant=self.tenant, id=row["machine"]).first()  # tenant-safe: explicit tenant filter
                         if row["machine"] else authored_machine(step.id))
                    machines[key] = machine_refusal(m)
                reason = machines[key]
            if reason is None and step is not None and step.has_gate("tool_life"):
                if step.id not in tools:
                    refused = start_refusals(step)
                    tools[step.id] = refused[0][1] if refused else None
                reason = tools[step.id]
            if reason is None and row["qty_ready"] == 0 and row["qty_unavailable"]:
                reason = (f"{row['qty_unavailable']} waiting part(s) can't start: on hold, "
                          f"quarantined or at a life limit.")
            if reason:
                row["readiness"] = "blocked"
                row["blocked_reason"] = reason

    def _rows(self):
        """Compute the ranked aggregate as a Python list of row dicts."""
        tenant = self.tenant
        params = self.request.query_params

        # Active-hold subquery: hold row exists, not cleared, not voided (matches
        # WorkOrderHold's unique-open-per-WO constraint condition).
        active_holds = WorkOrderHold.unscoped.filter(
            tenant=tenant,
            work_order=OuterRef("part__work_order_id"),
            cleared_at__isnull=True,
            is_voided=False,
        )

        # Whose work is it (user decision 2026-11-04): an operator finishes their own work
        # before being offered new work. A visit someone else has in hand — in progress
        # under them, or in an open load (BatchExecution) and not ours — isn't waiting
        # for anyone else, so it drops out; our own in-progress visits lead the queue.
        me = getattr(self.request.user, "pk", None)
        mine = Q(status="IN_PROGRESS", assigned_to_id=me)
        # Parts that can't start aren't ready: on hold, quarantined, or at a life limit
        # (the start gate refuses each). Counted apart so a row of only those says why
        # (scheduling review 2026-11-13).
        from Tracker.services.scheduling.data import _life_limited_part_ids
        life_limited = list(_life_limited_part_ids(tenant))
        cant_start = Q(part__part_status__in=status_meaning.UNDER_A_HOLD) | Q(part_id__in=life_limited)
        in_open_load = Exists(BatchExecution.unscoped.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, step_id=OuterRef("step_id"), parts=OuterRef("part_id"),
            completed_at__isnull=True))
        rows_qs = (
            StepExecution.unscoped.filter(
                tenant=tenant,
                exited_at__isnull=True,
                status__in=["PENDING", "IN_PROGRESS"],
                # Null-part rows are receiving / OSP-return inspections — not
                # part of the operator's work queue.
                part__isnull=False,
            )
            .exclude(Q(status="IN_PROGRESS", assigned_to__isnull=False) & ~Q(assigned_to_id=me))
            .exclude(in_open_load & ~Q(assigned_to_id=me))
            .values(
                "part__work_order_id",
                "part__work_order__ERP_id",
                "part__work_order__priority",
                "part__work_order__expected_completion",
                "part__part_type__name",
                "step_id",
                "step__name",
                "step__work_center_id",
                "step__work_center__kind",
            )
            .annotate(
                # Waiting = nobody's started it; our own in-progress pieces count apart.
                qty_ready=Count("part_id", distinct=True, filter=~mine & ~cant_start),
                qty_unavailable=Count("part_id", distinct=True, filter=~mine & cant_start),
                qty_mine=Count("part_id", distinct=True, filter=mine),
                earliest_entered_at=Min("entered_at"),
                is_held=Exists(active_holds),
            )
        )

        def _scoped(qs, p):
            """The request's filters, for rows reached through `p` ("part__" from an
            execution, "" from a part)."""
            wo = params.get("wo")
            if wo:
                qs = qs.filter(**{f"{p}work_order_id": wo})
            # Surface routing: filter by the step's work-center kind (e.g.
            # PRODUCTION for the operator queue) and/or a specific work-center or
            # set of work-centers (e.g. the current operator's memberships). Rows
            # with no work-center set (unmapped steps) drop out of the kind filter
            # but appear when no filter is set — see Documents/WORK_CENTER_DESIGN.md.
            kind = params.get("kind")
            if kind:
                qs = qs.filter(step__work_center__kind=kind)
            wc = params.get("work_center")
            if wc:
                qs = qs.filter(step__work_center_id=wc)
            wcs_csv = params.get("work_center__in")
            if wcs_csv:
                wc_ids = [w for w in wcs_csv.split(",") if w]
                if wc_ids:
                    qs = qs.filter(step__work_center_id__in=wc_ids)
            term = (params.get("search") or "").strip()
            if term:
                qs = qs.filter(
                    Q(**{f"{p}work_order__ERP_id__icontains": term})
                    | Q(step__name__icontains=term)
                )
            return qs

        rows_qs = _scoped(rows_qs, "part__")

        # Fallback rank (rows the planner hasn't scheduled): blocked sink last;
        # then priority (1=Urgent .. 4=Low), due date, aging.
        rows_qs = rows_qs.order_by(
            "is_held",
            "part__work_order__priority",
            "part__work_order__expected_completion",
            "earliest_entered_at",
        )

        # APS schedule order: the earliest planned start per (WO, step) on the
        # live committed schedule. Scheduled rows lead in planned order; anything
        # the solver didn't place keeps the heuristic order above. So the floor
        # works the plan when there is one and degrades gracefully when there
        # isn't. (Assignment-driven "your work today" is a later, bigger shift.)
        sched_meta = self._scheduled_meta()

        def _meta(wo_id, step_id):
            return sched_meta.get((wo_id, step_id)) or {}

        # Unstarted parts at their current step on a RELEASED order: a new part waits
        # at its first step with no StepExecution until someone starts it (that is
        # what "unstarted" means — reduce_work_order_quantity cancels exactly these),
        # so a freshly released order was in nobody's queue and new work could only
        # be started from the WO page (Operator walk 2026-10-20). Counted as ready.
        open_here = StepExecution.unscoped.filter(  # tenant-safe: correlated to the scoped outer part
            part=OuterRef("pk"), step=OuterRef("step_id"), exited_at__isnull=True)
        active_holds_part = WorkOrderHold.unscoped.filter(
            tenant=tenant, work_order=OuterRef("work_order_id"),
            cleared_at__isnull=True, is_voided=False)
        unstarted_qs = _scoped(
            Parts.unscoped.filter(  # tenant-safe: tenant=tenant explicitly
                tenant=tenant, archived=False, part_status="PENDING", step__isnull=False,
                work_order__released_at__isnull=False,
            ).exclude(work_order__workorder_status__in=["COMPLETED", "CANCELLED"])
            .exclude(Exists(open_here)),
            "",
        ).values(
            "work_order_id", "work_order__ERP_id", "work_order__priority",
            "work_order__expected_completion", "part_type__name", "step_id", "step__name",
            "step__work_center_id", "step__work_center__kind",
        ).annotate(
            # Unstarted parts are PENDING, so only a life limit stops them here.
            qty_ready=Count("id", distinct=True, filter=~Q(id__in=life_limited)),
            qty_unavailable=Count("id", distinct=True, filter=Q(id__in=life_limited)),
            earliest_entered_at=Min("work_order__released_at"),
            is_held=Exists(active_holds_part),
        )
        merged = {(r["part__work_order_id"], r["step_id"]): dict(r) for r in rows_qs}
        for u in unstarted_qs:
            key = (u["work_order_id"], u["step_id"])
            if key in merged:
                merged[key]["qty_ready"] += u["qty_ready"]
                merged[key]["qty_unavailable"] += u["qty_unavailable"]
                continue
            merged[key] = {
                "part__work_order_id": u["work_order_id"],
                "part__work_order__ERP_id": u["work_order__ERP_id"],
                "part__work_order__priority": u["work_order__priority"],
                "part__work_order__expected_completion": u["work_order__expected_completion"],
                "part__part_type__name": u["part_type__name"],
                "step_id": u["step_id"], "step__name": u["step__name"],
                "step__work_center_id": u["step__work_center_id"],
                "step__work_center__kind": u["step__work_center__kind"],
                "qty_ready": u["qty_ready"], "qty_unavailable": u["qty_unavailable"], "qty_mine": 0,
                "earliest_entered_at": u["earliest_entered_at"],
                "is_held": u["is_held"],
            }
        # Same fallback rank as the query's order_by, now over both sources.
        _far = timezone.now() + timedelta(days=36500)
        ranked = sorted(merged.values(), key=lambda r: (
            r["is_held"],
            r["part__work_order__priority"] if r["part__work_order__priority"] is not None else 99,
            r["part__work_order__expected_completion"] or _far.date(),
            r["earliest_entered_at"] or _far,
        ))

        rows = [
            {
                "work_order": r["part__work_order_id"],
                "work_order_erp_id": r["part__work_order__ERP_id"],
                "step": r["step_id"],
                "step_name": r["step__name"],
                "part_type_name": r["part__part_type__name"],
                "priority": r["part__work_order__priority"],
                "expected_completion": r["part__work_order__expected_completion"],
                "qty_ready": r["qty_ready"],
                "qty_mine": r["qty_mine"],
                "earliest_entered_at": r["earliest_entered_at"],
                "is_held": r["is_held"],
                "qty_unavailable": r.get("qty_unavailable", 0),
                "readiness": "blocked" if r["is_held"] else "ready",
                "blocked_reason": "The work order is on hold." if r["is_held"] else None,
                "work_center": r["step__work_center_id"],
                "work_center_kind": r["step__work_center__kind"],
                "scheduled_start": _meta(r["part__work_order_id"], r["step_id"]).get("start"),
                # The machine the schedule assigned this cohort to (null = none / unscheduled).
                "machine": _meta(r["part__work_order_id"], r["step_id"]).get("machine_id"),
                "machine_name": _meta(r["part__work_order_id"], r["step_id"]).get("machine_name"),
            }
            for r in ranked
        ]
        self._apply_my_quarantine(rows)
        self._apply_first_piece(rows)
        self._apply_blockers(rows)

        # Stable re-rank onto the schedule: blocked still sink last; scheduled
        # rows lead, ordered by planned start; unscheduled rows keep their
        # heuristic order (Python sort is stable). The mixed int/datetime third
        # key is safe — it's only compared within a same-`scheduled?` group.
        rows.sort(key=lambda row: (
            row["readiness"] == "blocked",
            0 if row["qty_mine"] else 1,  # finish your own work first
            0 if row["scheduled_start"] is not None else 1,
            row["scheduled_start"] if row["scheduled_start"] is not None else 0,
        ))

        readiness = params.get("readiness")
        if readiness in ("ready", "blocked"):
            rows = [row for row in rows if row["readiness"] == readiness]

        # Machine scoping (station pull): the assigned machine comes from the schedule map,
        # not the StepExecution grain, so filter in Python after the rows are built. A row
        # the solver didn't place (machine=None) is excluded by a machine filter.
        machine = params.get("machine")
        if machine:
            rows = [row for row in rows if row["machine"] and str(row["machine"]) == machine]
        machines_csv = params.get("machine__in")
        if machines_csv:
            mids = {m for m in machines_csv.split(",") if m}
            rows = [row for row in rows if row["machine"] and str(row["machine"]) in mids]

        return rows

    @extend_schema(responses=WorkQueueRowSerializer(many=True))
    def list(self, request, *args, **kwargs):
        rows = self._rows()
        page = self.paginate_queryset(rows)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(rows, many=True).data)
