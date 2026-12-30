"""The work-order lifecycle, end to end in one plant (New York): an order's demand
through planning, starts, scrap and make-up, splits and undo, a pegged component,
short-close, shipping (new build, repair cores, exchange stock), cancel and delete, a
quantity change and completion. Stage tests each see one move; the bugs live where the
moves meet.

After EVERY stage:
- every unit is on its order, or deliberately on none (rebuilt stock);
- per line, planned + remaining = ordered (nothing counted twice), and the order page,
  order book, Shipping card and on-time delivery agree on what shipped;
- the order's status matches its lines: open while anything is owed, in progress once
  any job started or finished, completed only when nothing is owed; a status set by hand
  is never overwritten;
- serials are unique tenant-wide, and no live unit sits on an ended work order;
- the RFI order commits nothing;
- the plan is out of date whenever demand changed.

Failures are collected per stage and reported together, so one run shows every stage
that breaks rather than stopping at the first.
"""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count
from django.utils import timezone

from Tracker.models import (
    Companies, OrderLine, Orders, OrdersStatus, Parts, PartsStatus, PartTypes, Processes, ProcessStatus,
    ProcessStep, StepExecution, Steps, Tenant, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase

ENDED_WO = (WorkOrderStatus.COMPLETED, WorkOrderStatus.CANCELLED)


class WorkOrderLifecycleScenarioTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        Tenant.objects.filter(pk=self.tenant_a.pk).update(default_timezone="America/New_York")
        self.tenant_a.refresh_from_db()
        t = self.tenant_a
        self.pt = PartTypes.objects.create(tenant=t, name="InjL", ID_prefix="L")
        self.process = Processes.objects.create(tenant=t, name="BuildL", part_type=self.pt,
                                                status=ProcessStatus.APPROVED, is_current_version=True)
        self.turn = Steps.objects.create(tenant=t, name="TurnL", part_type=self.pt)
        self.ship_step = Steps.objects.create(tenant=t, name="ShipL", part_type=self.pt, step_type="TERMINAL",
                                              is_terminal=True, terminal_status="SHIPPED")
        ProcessStep.objects.create(process=self.process, step=self.turn, order=1, is_entry_point=True)
        ProcessStep.objects.create(process=self.process, step=self.ship_step, order=2)
        # An approved rework route for the same part type, throughout: an addition to the
        # build route, never a second one (new build is the base track).
        self.rework = Processes.objects.create(tenant=t, name="ReworkL", part_type=self.pt,
                                               status=ProcessStatus.APPROVED, is_remanufactured=True)
        redo = Steps.objects.create(tenant=t, name="RedoL", part_type=self.pt)
        ProcessStep.objects.create(process=self.rework, step=redo, order=1, is_entry_point=True)
        ProcessStep.objects.create(process=self.rework, step=self.ship_step, order=2)
        self.acme = Companies.objects.create(tenant=t, name="Lakes L", is_customer=True)
        self.grant_tenant_permissions(self.user_a, t, [
            'view_workorder', 'change_workorder', 'add_workorder', 'delete_workorder', 'cancel_workorder',
            'view_parts', 'view_orders', 'view_customershipment', 'view_orderline', 'change_orderline',
            'add_orderline', 'full_tenant_access'])
        self.authenticate_as(self.user_a, t)
        self.failures = []
        self.hand_set = {}        # order id -> the status set by hand
        self.rebuilt_stock = set()  # part ids deliberately on no order
        self.left_in_work = set()   # serials a cancel named as left in work

    # --- helpers --------------------------------------------------------------

    def _due(self, days=20):
        return timezone.localdate() + timedelta(days=days)

    def _order(self, name, status=OrdersStatus.PENDING):
        return Orders.objects.create(tenant=self.tenant_a, name=name, order_number=name, company=self.acme,
                                     order_status=status)

    def _line(self, order, n, qty, fulfilment='NEW_BUILD'):
        return OrderLine.objects.create(tenant=self.tenant_a, order=order, line_number=n, part_type=self.pt,
                                        quantity=qty, due_date=self._due(), fulfilment=fulfilment)

    def _units(self, wo):
        return list(Parts.objects.filter(work_order=wo, archived=False).order_by("ERP_id"))

    def _start(self, part):
        from Tracker.services.mes.work_order import mark_started
        part.refresh_from_db()
        se = StepExecution.objects.open().filter(part=part).first()
        if se is None:
            se = StepExecution.objects.create(tenant=self.tenant_a, part=part, step=part.step, visit_number=1,
                                              status="IN_PROGRESS")
        StepExecution.objects.filter(pk=se.pk).update(
            status="IN_PROGRESS", started_at=timezone.now(), assigned_to=self.user_a,
            training_authorization={"authorized": True, "missing": [], "verified": []})
        Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.IN_PROGRESS)
        mark_started(part.work_order)

    def _finish(self, part):
        """Its work done at Turn: on to the Ship step, ready to go."""
        from Tracker.services.mes.parts import advance_part_step
        self._start(part)
        part.refresh_from_db()
        advance_part_step(part, operator=self.user_a, skip_gate_check=True)
        part.refresh_from_db()

    def _ship(self, parts, order):
        from Tracker.services.mes.shipping import ship
        return ship(tenant=self.tenant_a, user=self.user_a, parts=parts, customer=self.acme, order=order)

    def _cancel(self, stage, wo):
        """Cancel `wo`: the units it leaves live must be exactly those it names."""
        from Tracker.services.mes.parts import TERMINAL_PART_STATUSES
        from Tracker.services.mes.work_order import cancel_work_order
        wo.refresh_from_db()
        cancel_work_order(wo, user=self.user_a)
        named = set(getattr(wo, 'units_in_work', None) or ())
        live = set(Parts.objects.filter(work_order=wo, archived=False)
                   .exclude(part_status__in=TERMINAL_PART_STATUSES).values_list('ERP_id', flat=True))
        self._soft(stage, live == named, f"cancelling {wo.ERP_id} left {sorted(live)} live, named {sorted(named)}")
        self.left_in_work |= named

    def _fresh_plan(self):
        """A plan that has just read the shop: anything that changes demand after this
        must leave it out of date."""
        from Tracker.models import OptimizationConfig, ScheduleResult
        now = timezone.now()
        ScheduleResult.objects.filter(tenant=self.tenant_a).update(is_active=False)
        cfg, _ = OptimizationConfig.objects.get_or_create(tenant=self.tenant_a)
        OptimizationConfig.objects.filter(pk=cfg.pk).update(plan_changed_at=now - timedelta(minutes=5))
        self.plan = ScheduleResult.objects.create(tenant=self.tenant_a, horizon_start=now,
                                                  horizon_end=now + timedelta(days=30), is_active=True,
                                                  data_read_at=now)

    def _soft(self, stage, ok, msg):
        if not ok:
            self.failures.append(f"{stage}: {msg}")

    def _refused(self, stage, fn, what):
        """`fn` must refuse (ValueError, or an HTTP 4xx)."""
        try:
            r = fn()
        except ValueError:
            return
        code = getattr(r, "status_code", None)
        self._soft(stage, code is not None and 400 <= code < 500,
                   f"{what} wasn't refused ({code if code is not None else 'no error'})")

    # --- the invariants ---------------------------------------------------------

    def _check(self, stage, *, demand_changed):
        from Tracker.services.mes.order_book import order_book, order_detail
        from Tracker.services.mes.parts import TERMINAL_PART_STATUSES
        from Tracker.services.mes.shipping import delivery_performance, order_shipping
        from Tracker.services.scheduling.staleness import out_of_date
        t = self.tenant_a
        orders = list(Orders.objects.filter(tenant=t))

        n = int(stage.split()[0][0])   # the stage number, for the not-vacuous guards
        # Every unit is on its order, or deliberately on none.
        units_checked = 0
        for p in Parts.objects.filter(tenant=t, archived=False).select_related('work_order'):
            wo = p.work_order
            if p.id in self.rebuilt_stock or wo is None or wo.related_order_id is None:
                continue
            units_checked += 1
            self._soft(stage, p.order_id == wo.related_order_id,
                       f"{p.ERP_id} on {wo.ERP_id} (order {wo.related_order.name}) is on order "
                       f"{p.order.name if p.order_id else None}")

        self._soft(stage, units_checked > 0, "no units on an order to check")
        book = {r.order_id: r for r in order_book(self.user_a, t).rows}
        otd_checked = 0
        for o in orders:
            o.refresh_from_db()
            lines = list(OrderLine.objects.filter(order=o).exclude(status='CANCELLED'))
            ship_lines = {str(r["line_id"]): r for r in order_shipping(o)["lines"]}
            owed = False
            short = []
            for line in lines:
                planned, remaining = line.planned_quantity, line.remaining_quantity
                self._soft(stage, planned + remaining == line.quantity,
                           f"{o.name} line {line.line_number}: planned {planned} + remaining {remaining} "
                           f"!= ordered {line.quantity}")
                shipped = ship_lines.get(str(line.id), {}).get("shipped", 0)
                owed = owed or shipped < line.quantity
                if shipped < line.quantity:
                    short.append(f"L{line.line_number} {shipped}/{line.quantity} shipped, planned {planned}")
            # Shipped, four ways.
            card = sum(r["shipped"] for r in ship_lines.values())
            page = order_detail(o, self.user_a).row.progress.shipped
            self._soft(stage, card == page, f"{o.name}: Shipping card {card} != order page {page} shipped "
                                            f"(by line {[(r['line_id'], r['shipped'], r['ordered']) for r in ship_lines.values()]})")
            if str(o.id) in book:
                b = book[str(o.id)].progress.shipped
                self._soft(stage, b == page, f"{o.name}: order book {b} != order page {page} shipped")
            if page:
                otd_checked += 1
                otd = delivery_performance(t, units=Parts.objects.filter(order=o))
                self._soft(stage, otd["deliveries"] > 0 and not otd["unmeasured"],
                           f"{o.name}: on-time delivery doesn't measure its shipments ({otd})")

            # Status matches the lines.
            wos = list(WorkOrder.objects.filter(related_order=o, archived=False))
            started = any(w.workorder_status in (WorkOrderStatus.IN_PROGRESS, WorkOrderStatus.COMPLETED)
                          for w in wos)
            if o.id in self.hand_set:
                self._soft(stage, o.order_status == self.hand_set[o.id],
                           f"{o.name}: set {self.hand_set[o.id]} by hand, now {o.order_status}")
            elif o.order_status == OrdersStatus.RFI:
                pass
            elif owed:
                self._soft(stage, o.order_status != OrdersStatus.COMPLETED, f"{o.name}: COMPLETED while owed ({short})")
                if started:
                    self._soft(stage, o.order_status == OrdersStatus.IN_PROGRESS,
                               f"{o.name}: a job started, yet it reads {o.order_status}")
            elif lines and wos and all(w.workorder_status in ENDED_WO for w in wos):
                self._soft(stage, o.order_status == OrdersStatus.COMPLETED,
                           f"{o.name}: nothing owed and every job ended, yet it reads {o.order_status}")

        if n >= 5:   # units have shipped: on-time delivery was checked against real shipments
            self._soft(stage, otd_checked > 0, "nothing shipped to check on-time delivery against")

        # Serials unique; no live unit on an ended work order.
        dupes = list(Parts.objects.filter(tenant=t).values('ERP_id').annotate(n=Count('id')).filter(n__gt=1)
                     .values_list('ERP_id', flat=True))
        self._soft(stage, not dupes, f"duplicate serials {dupes}")
        # A cancel leaves units already in work on the floor, named to the canceller
        # (ruling 12/08): exactly those may stay live on an ended job, nothing else.
        stranded = [(e, s) for e, s in Parts.objects.filter(
            tenant=t, archived=False, work_order__workorder_status__in=ENDED_WO)
            .exclude(part_status__in=TERMINAL_PART_STATUSES).values_list('ERP_id', 'part_status')
            if e not in self.left_in_work]
        self._soft(stage, not stranded, f"live units on an ended work order, not named by a cancel {stranded}")

        # The RFI order commits nothing.
        self._soft(stage, not Parts.objects.filter(order=self.rfi).exists()
                   and not WorkOrder.objects.filter(related_order=self.rfi).exists(),
                   "the RFI order has units or work orders")

        if demand_changed:
            self.plan.refresh_from_db()
            self._soft(stage, self.plan.is_stale or out_of_date(self.plan), "demand changed, plan not out of date")

    # --- the scenario -------------------------------------------------------------

    def test_the_lifecycle_holds_through_an_order(self):
        import traceback
        try:
            self._scenario()
        except Exception as e:   # a stage that can't go on: reported with what came before it
            where = traceback.extract_tb(e.__traceback__)
            line = next((f.lineno for f in reversed(where) if f.filename == __file__), None)
            self.failures.append(f"STOPPED at line {line}: {type(e).__name__}: {e}")
        self.assertFalse(self.failures, "\n" + "\n".join(self.failures))

    def _scenario(self):
        from Tracker.services.mes.order_line import CannotPlan, plan_order_line
        from Tracker.services.mes.work_order import plan_work_order
        t, user = self.tenant_a, self.user_a

        # 1. An order with two lines (new build 10, repair & return 3), an RFI order, and an
        # order held by hand. Line 1 planned from the order panel; line 2 on the form.
        self._fresh_plan()
        self.order = self._order("A-L")
        line1 = self._line(self.order, 1, 10)
        line2 = self._line(self.order, 2, 3, fulfilment='REPAIR_RETURN')
        self.rfi = self._order("R-L", status=OrdersStatus.RFI)
        rfi_line = self._line(self.rfi, 1, 5)
        held = self._order("H-L")
        held_line = self._line(held, 1, 2)
        held_wo = plan_order_line(held_line, user=user)
        Orders.objects.filter(pk=held.pk).update(order_status=OrdersStatus.ON_HOLD)
        self.hand_set[held.id] = OrdersStatus.ON_HOLD
        wo1 = plan_order_line(line1, user=user)
        r = self.client.post("/api/WorkOrders/", {
            "ERP_id": "WO-L2", "quantity": 3, "process": str(self.process.id),
            "related_order": str(self.order.id), "order_line": str(line2.id)}, format="json")
        self._soft("1", r.status_code == 201, f"line 2's work order on the form: {r.status_code} {r.content[:300]}")
        with self.assertRaises(CannotPlan):
            plan_order_line(rfi_line, user=user)
        self._refused("1", lambda: plan_work_order(tenant=t, process=self.process, quantity=1,
                                                   related_order=self.rfi, auto_explode=False),
                      "planning onto the RFI order (plan_work_order)")
        self._refused("1", lambda: self.client.post("/api/WorkOrders/", {
            "ERP_id": "WO-RFI", "quantity": 1, "process": str(self.process.id),
            "related_order": str(self.rfi.id)}, format="json"), "a work order with units on the RFI order (form)")
        self._check("1", demand_changed=True)

        # 2. Start work; scrap 2 and make them up; lower parts started by 1 (unstarted).
        from Tracker.services.mes.makeup import create_makeup_parts
        from Tracker.services.mes.part_status import scrap_part
        self._fresh_plan()
        units = self._units(wo1)
        for u in units[:4]:
            self._start(u)
        for u in units[:2]:
            u.refresh_from_db()
            scrap_part(u, reason="Cracked", user=user)
        create_makeup_parts(wo1, user=user)
        wo1.refresh_from_db()
        r = self.client.post(f"/api/WorkOrders/{wo1.id}/set_quantity/", {"quantity": wo1.quantity - 1},
                             format="json")
        self._soft("2", r.status_code == 200, f"lowering parts started: {r.status_code} {r.content[:300]}")
        self._check("2", demand_changed=True)

        # 3. Split 4 unstarted units by quantity; a rework split of 1 finished unit; undo
        # the quantity split.
        from Tracker.services.mes.work_order import split_work_order, undo_split
        self._fresh_plan()
        wo1.refresh_from_db()
        child = split_work_order(wo1, reason="QUANTITY", actor=user, new_erp_id="WO-L1-Q", quantity=4)
        done = self._units(wo1)[2]   # started in stage 2
        self._finish(done)
        rework = split_work_order(wo1, reason="REWORK", actor=user, new_erp_id="WO-L1-RW", part_ids=[done.id],
                                  target_process_id=self.rework.id)
        child.refresh_from_db()
        undo_split(child, user)
        self._check("3", demand_changed=True)

        # 4. A pegged component: explode under line 1's job, then split the component.
        from Tracker.models import BOM, BOMLine
        from Tracker.services.mes.bom_explosion import explode_work_order_tx
        self._fresh_plan()
        cpt = PartTypes.objects.create(tenant=t, name="NozL", ID_prefix="N")
        cproc = Processes.objects.create(tenant=t, name="NozP", part_type=cpt, status=ProcessStatus.APPROVED,
                                         is_current_version=True, is_disassembly=False)
        cstep = Steps.objects.create(tenant=t, name="NozOp", part_type=cpt)
        ProcessStep.objects.create(process=cproc, step=cstep, order=1, is_entry_point=True)
        bom = BOM.objects.create(tenant=t, part_type=self.pt, revision="A", bom_type='ASSEMBLY', status='RELEASED',
                                 is_current_version=True)
        BOMLine.objects.create(tenant=t, bom=bom, component_type=cpt, quantity=Decimal(1), source='MAKE',
                               line_number=1)
        wo1.refresh_from_db()
        explode_work_order_tx(wo1, user=user)
        comp = WorkOrder.objects.get(pegged_to_workorder=wo1, archived=False)
        comp_child = split_work_order(comp, reason="QUANTITY", actor=user, new_erp_id="WO-NOZ-Q", quantity=2)
        self._check("4", demand_changed=True)

        # 5. Short-close line 1's job, giving the shortfall back; one unit moved to a split
        # child whose quantity is raised. Three ship first, so it built something.
        from Tracker.services.mes.work_order import short_close_work_order
        self._fresh_plan()
        wo1.refresh_from_db()
        live = [u for u in self._units(wo1) if u.part_status not in ('SCRAPPED', 'CANCELLED')]
        for u in live[:3]:
            self._finish(u)
        self._ship(live[:3], self.order)
        wo1.refresh_from_db()
        open_units = [u for u in self._units(wo1) if u.part_status not in ('SCRAPPED', 'CANCELLED', 'SHIPPED')]
        moved, rest = open_units[0], open_units[1:]
        child2 = split_work_order(wo1, reason="OPERATION", actor=user, new_erp_id="WO-L1-Q2",
                                  part_ids=[rest[0].id])
        rest = rest[1:]
        dispositions = {str(moved.id): {'action': 'MOVE', 'target_work_order': str(child2.id)}}
        dispositions.update({str(u.id): {'action': 'SCRAP'} for u in rest})
        wo1.refresh_from_db()
        short_close_work_order(wo1, reason="Customer cut the order", user=user, dispositions=dispositions,
                               return_shortfall=True, raise_targets={str(child2.id): True})
        self._check("5", demand_changed=True)

        # 6. Ship what's done: the split child's units, two repair cores rebuilt on their
        # teardown job, and an exchange unit rebuilt to stock against a second order.
        from Tracker.services.reman.core_part import create_core
        from Tracker.services.reman.rebuild_execution import complete_rebuild
        self._fresh_plan()
        for u in self._units(child2):
            if u.part_status not in ('SCRAPPED', 'CANCELLED', 'SHIPPED'):
                self._finish(u)
        self._ship([u for u in self._units(child2) if u.part_status not in ('SCRAPPED', 'CANCELLED', 'SHIPPED')],
                   self.order)
        teardown = WorkOrder.objects.create(tenant=t, ERP_id="TD-L", quantity=0, related_order=self.order)
        cores = [create_core(tenant=t, core_type=self.pt, customer=self.acme, fulfilment_mode='REPAIR_RETURN',
                             order=self.order, work_order=teardown, status='IN_REBUILD', received_by=user,
                             received_date=timezone.localdate()) for _ in range(2)]
        for c in cores:
            complete_rebuild(c, user)
            c.refresh_from_db()
        self._ship([c.part for c in cores], self.order)
        second = self._order("B-L")
        self._line(second, 1, 1, fulfilment='EXCHANGE')
        xtd = WorkOrder.objects.create(tenant=t, ERP_id="TD-LX", quantity=0, related_order=second)
        xcore = create_core(tenant=t, core_type=self.pt, customer=self.acme, fulfilment_mode='EXCHANGE',
                            order=second, work_order=xtd, status='IN_REBUILD', received_by=user,
                            received_date=timezone.localdate())
        xcore = complete_rebuild(xcore, user)
        xcore.refresh_from_db()
        self.rebuilt_stock.add(xcore.part_id)
        self._check("6 rebuilt to stock", demand_changed=False)
        self._ship([xcore.part], second)
        self._check("6", demand_changed=True)

        # 7. Cancel the rework child with its unit in work; delete attempts (a finished
        # job, a job with units); parts started to 0 on an unstarted job.
        self._fresh_plan()
        for u in self._units(rework):
            self._start(u)
        self._cancel("7", rework)
        self._refused("7", lambda: self.client.delete(f"/api/WorkOrders/{wo1.id}/"), "deleting a finished job")
        self._refused("7", lambda: self.client.delete(f"/api/WorkOrders/{comp.id}/"), "deleting a job with units")
        r = self.client.post(f"/api/WorkOrders/{comp_child.id}/set_quantity/", {"quantity": 0}, format="json")
        self._soft("7", r.status_code == 200, f"parts started to 0: {r.status_code} {r.content[:300]}")
        self._cancel("7", held_wo)
        from Tracker.services.mes.makeup import create_makeup_parts as _mu
        from Tracker.services.mes.work_order import bulk_add_parts_to_workorder, increase_work_order_quantity
        held_wo.refresh_from_db()
        for what, fn in (("adding parts", lambda: bulk_add_parts_to_workorder(held_wo, self.pt, self.turn, 1,
                                                                             count_as_started=True)),
                         ("raising parts started", lambda: increase_work_order_quantity(held_wo, 5)),
                         ("make-up", lambda: _mu(held_wo, user=user))):
            before = Parts.objects.filter(work_order=held_wo).count()
            try:
                fn()
            except ValueError:
                pass
            self._soft("7", Parts.objects.filter(work_order=held_wo).count() == before,
                       f"{what} created units on a cancelled job")
        self._check("7", demand_changed=True)

        # 8. Lower line 2 to what was delivered (accept the short), add a line, plan it,
        # complete everything.
        self._fresh_plan()
        form_wo = WorkOrder.objects.filter(ERP_id="WO-L2").first()
        if form_wo is not None and form_wo.workorder_status not in ENDED_WO:
            self._cancel("8", form_wo)
        r = self.client.patch(f"/api/OrderLines/{line2.id}/", {"quantity": 2}, format="json")
        self._soft("8", r.status_code == 200, f"lowering line 2: {r.status_code} {r.content[:300]}")
        self._check("8 short accepted", demand_changed=True)
        self._fresh_plan()
        r = self.client.post("/api/OrderLines/", {
            "order": str(self.order.id), "line_number": 3, "part_type": str(self.pt.id), "quantity": 1,
            "due_date": str(self._due()), "fulfilment": "NEW_BUILD"}, format="json")
        self._soft("8", r.status_code == 201, f"adding line 3: {r.status_code} {r.content[:300]}")
        line3 = OrderLine.objects.get(order=self.order, line_number=3)
        wo3 = plan_order_line(line3, user=user)
        self._check("8 new line", demand_changed=True)
        # Line 1's given-back shortfall is still owed: plan it too, and ship both.
        wo1b = plan_order_line(line1, user=user)
        for w in (wo3, wo1b):
            for u in self._units(w):
                self._finish(u)
            self._ship(self._units(w), self.order)
        for w in WorkOrder.objects.filter(pegged_to_workorder=wo1, archived=False).exclude(
                workorder_status__in=ENDED_WO):
            self._cancel("8", w)
        self.order.refresh_from_db()
        from Tracker.services.mes.shipping import order_shipping
        owed = [(r["line_id"], r["shipped"], r["ordered"]) for r in order_shipping(self.order)["lines"]
                if r["shipped"] < r["ordered"]]
        still_open = list(WorkOrder.objects.filter(related_order=self.order, archived=False)
                          .exclude(workorder_status__in=ENDED_WO).values_list('ERP_id', 'workorder_status'))
        self._soft("8", self.order.order_status == OrdersStatus.COMPLETED,
                   f"everything delivered, the order reads {self.order.order_status} "
                   f"(lines short {owed}, jobs open {still_open})")
        self._check("8 done", demand_changed=False)
