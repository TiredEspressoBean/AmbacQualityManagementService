"""Work-order lifecycle round 1: an order completes only when its lines are fulfilled;
parts started is the quantity, scrapped units included; units are the order's from
birth; an ended work order takes no more parts; a split keeps everything that plans and
pegs its units; serials are never reused; the traveler finishes."""
from datetime import timedelta

from django.utils import timezone

from Tracker.models import (
    Companies, OrderLine, Orders, OrdersStatus, Parts, PartsStatus, PartTypes, Processes, ProcessStatus,
    ProcessStep, Steps, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase


class _Lifecycle(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="Inj84", ID_prefix="J")
        self.process = Processes.objects.create(tenant=self.tenant_a, name="P84", part_type=self.pt,
                                                status=ProcessStatus.APPROVED)
        self.s1 = Steps.objects.create(tenant=self.tenant_a, name="Turn84", part_type=self.pt)
        self.s2 = Steps.objects.create(tenant=self.tenant_a, name="Ship84", part_type=self.pt,
                                       step_type="TERMINAL", is_terminal=True, terminal_status="SHIPPED")
        ProcessStep.objects.create(process=self.process, step=self.s1, order=1, is_entry_point=True)
        ProcessStep.objects.create(process=self.process, step=self.s2, order=2)
        self.acme = Companies.objects.create(tenant=self.tenant_a, name="Lakes 84", is_customer=True)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_workorder', 'change_workorder', 'add_workorder', 'delete_workorder', 'view_parts',
            'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)

    def _order(self, qty):
        o = Orders.objects.create(tenant=self.tenant_a, name=f"O84-{qty}", company=self.acme,
                                  order_status=OrdersStatus.IN_PROGRESS)
        line = OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt,
                                        quantity=qty, due_date=timezone.localdate() + timedelta(days=9))
        return o, line

    def _wo(self, qty, **kw):
        from Tracker.services.mes.work_order import plan_work_order
        return plan_work_order(tenant=self.tenant_a, process=self.process, quantity=qty, auto_explode=False, **kw)


class OrderCompletionTests(_Lifecycle):

    def test_an_order_with_a_line_still_owed_doesnt_complete(self):
        """1."""
        from Tracker.services.mes.work_order import cascade_order_status
        o, line = self._order(2)
        wo = self._wo(1, related_order=o, order_line=line)
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        wo.refresh_from_db()
        cascade_order_status(wo)
        o.refresh_from_db()
        self.assertNotEqual(o.order_status, OrdersStatus.COMPLETED)

    def test_planning_onto_a_completed_order_reopens_it_in_progress(self):
        """1: one helper. Its earlier jobs did work, so it reads in progress."""
        o, _line = self._order(1)
        done = self._wo(1, related_order=o)
        WorkOrder.objects.filter(pk=done.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        Orders.objects.filter(pk=o.pk).update(order_status=OrdersStatus.COMPLETED)
        o.refresh_from_db()
        self._wo(1, related_order=o)
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.IN_PROGRESS)

    def test_an_open_order_with_nothing_started_reads_pending(self):
        """1: the opposite case — a cancelled job did no work."""
        from Tracker.services.mes.work_order import open_order_status
        o, _line = self._order(1)
        gone = self._wo(1, related_order=o)
        WorkOrder.objects.filter(pk=gone.pk).update(workorder_status=WorkOrderStatus.CANCELLED)
        self._wo(1, related_order=o)
        self.assertEqual(open_order_status(o), OrdersStatus.PENDING)


class PartsStartedTests(_Lifecycle):

    def _set(self, wo, q):
        return self.client.post(f"/api/WorkOrders/{wo.id}/set_quantity/", {"quantity": q}, format="json")

    def test_setting_the_shown_quantity_adds_nothing_and_lowering_cancels(self):
        """2: against the quantity, scrapped included."""
        wo = self._wo(3)
        Parts.objects.filter(work_order=wo).order_by("ERP_id").first().__class__.objects.filter(
            pk=Parts.objects.filter(work_order=wo).order_by("ERP_id").first().pk).update(part_status=PartsStatus.SCRAPPED)
        r = self._set(wo, 3)
        self.assertEqual((r.status_code, r.json()["added"]), (200, 0), r.content)
        r = self._set(wo, 2)
        self.assertEqual((r.status_code, r.json()["cancelled"]), (200, 1), r.content)
        wo.refresh_from_db()
        self.assertEqual(wo.quantity, 2)

    def test_zero_is_a_cancel_and_needs_its_permission(self):
        """5."""
        wo = self._wo(2)
        r = self._set(wo, 0)
        self.assertEqual(r.status_code, 403, r.content)
        from django.contrib.auth.models import Permission
        from Tracker.models import TenantGroup
        TenantGroup.objects.get(tenant=self.tenant_a, name=f"TestGroup_{self.user_a.username}_{self.tenant_a.slug}") \
            .permissions.add(Permission.objects.get(codename='cancel_workorder'))
        r = self._set(wo, 0)
        self.assertEqual(r.status_code, 200, r.content)
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, WorkOrderStatus.CANCELLED)

    def test_an_order_made_with_no_units_gets_its_target_from_the_add(self):
        """4: no target pinned to 0."""
        from Tracker.services.mes.work_order import bulk_add_parts_to_workorder
        o, line = self._order(2)
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-84z", quantity=0, process=self.process,
                                      related_order=o, order_line=line)
        bulk_add_parts_to_workorder(wo, self.pt, self.s1, 2, count_as_started=True)
        line.refresh_from_db()
        self.assertEqual(line.remaining_quantity, 0)

    def test_an_ended_work_order_takes_no_more_parts(self):
        """7."""
        from Tracker.services.mes.work_order import bulk_add_parts_to_workorder, increase_work_order_quantity
        wo = self._wo(1)
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        wo.refresh_from_db()
        with self.assertRaises(ValueError):
            increase_work_order_quantity(wo, 3)
        with self.assertRaises(ValueError):
            bulk_add_parts_to_workorder(wo, self.pt, self.s1, 1, count_as_started=True)

    def test_add_parts_on_an_order_with_units_makes_them(self):
        """10: numbered after what's there."""
        wo = self._wo(2)
        r = self.client.post(f"/api/WorkOrders/{wo.id}/bulk_add_parts/",
                             {"part_type": str(self.pt.id), "step": str(self.s1.id), "quantity": 2}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["count"], 2)

    def test_increase_marks_the_plan_stale(self):
        """13."""
        from Tracker.models import OptimizationConfig
        from Tracker.services.mes.work_order import increase_work_order_quantity
        cfg, _ = OptimizationConfig.objects.get_or_create(tenant=self.tenant_a)
        wo = self._wo(1)
        before = OptimizationConfig.objects.get(pk=cfg.pk).plan_changed_at
        increase_work_order_quantity(wo, 2)
        self.assertNotEqual(OptimizationConfig.objects.get(pk=cfg.pk).plan_changed_at, before)


class OrderFromBirthTests(_Lifecycle):

    def test_units_planned_from_a_line_are_the_orders(self):
        """3."""
        from Tracker.services.mes.order_line import plan_order_line
        o, line = self._order(2)
        wo = plan_order_line(line, user=self.user_a)
        self.assertEqual(set(Parts.objects.filter(work_order=wo).values_list("order_id", flat=True)), {o.id})


class DeleteTests(_Lifecycle):

    def test_a_work_order_with_live_units_cant_be_deleted(self):
        """6."""
        wo = self._wo(2)
        r = self.client.delete(f"/api/WorkOrders/{wo.id}/")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("2 live units", str(r.content))


class SplitTests(_Lifecycle):

    def test_a_split_keeps_release_dates_and_pegs_and_undo_restores_the_target(self):
        """8, 9."""
        from Tracker.services.mes.work_order import split_work_order, undo_split
        parent = self._wo(1)
        wo = self._wo(3)
        WorkOrder.objects.filter(pk=wo.pk).update(released_at=timezone.now(), pegged_to_workorder=parent,
                                                  expected_start=timezone.localdate())
        wo.refresh_from_db()
        target = wo.target_good_quantity
        part = Parts.objects.filter(work_order=wo).order_by("ERP_id").first()
        child = split_work_order(wo, reason="OPERATION", actor=self.user_a, new_erp_id="WO-84s",
                                 part_ids=[part.id])
        child.refresh_from_db()
        self.assertIsNotNone(child.released_at)
        self.assertEqual((child.pegged_to_workorder_id, child.expected_start),
                         (parent.id, wo.expected_start))
        WorkOrder.objects.filter(pk=child.pk).update(target_good_quantity=1)
        child.refresh_from_db()
        undo_split(child, self.user_a)
        wo.refresh_from_db()
        self.assertEqual(wo.target_good_quantity, target)


class SerialsTests(_Lifecycle):

    def test_make_up_never_reuses_a_moved_off_serial(self):
        """11."""
        from Tracker.services.mes.makeup import create_makeup_parts
        o, line = self._order(2)
        wo = self._wo(2, related_order=o, order_line=line)
        first = Parts.objects.filter(work_order=wo).order_by("ERP_id").first()
        Parts.objects.filter(pk=first.pk).update(part_status=PartsStatus.SCRAPPED)
        create_makeup_parts(wo)
        mu = Parts.objects.get(work_order=wo, is_makeup=True)
        other = self._wo(1)
        Parts.objects.filter(pk=mu.pk).update(work_order=other)   # moved off
        Parts.objects.filter(pk=Parts.objects.filter(work_order=wo, is_makeup=False)
                             .exclude(pk=first.pk).first().pk).update(part_status=PartsStatus.SCRAPPED)
        create_makeup_parts(wo)
        self.assertNotIn(mu.ERP_id, set(Parts.objects.filter(work_order=wo, is_makeup=True).values_list("ERP_id", flat=True)))


class OrderShippingTests(_Lifecycle):

    def _shipped_on_another_wo(self, order, erp):
        teardown = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id=f"TD-{erp}", quantity=1, process=self.process)
        return Parts.objects.create(tenant=self.tenant_a, ERP_id=erp, part_type=self.pt, order=order,
                                    work_order=teardown, step=self.s2, part_status=PartsStatus.SHIPPED)

    def test_the_shipping_card_counts_a_repair_core_and_exchange_stock(self):
        """Add-on: the order's linked units count, dealt as the order book deals them."""
        from Tracker.services.mes.shipping import order_shipping
        for fulfilment in ('REPAIR_RETURN', 'EXCHANGE'):
            with self.subTest(fulfilment=fulfilment):
                o, line = self._order(1)
                OrderLine.objects.filter(pk=line.pk).update(fulfilment=fulfilment)
                self._shipped_on_another_wo(o, f"R84-{fulfilment}")
                row = order_shipping(o)["lines"][0]
                self.assertEqual((row["shipped"], row["state"]), (1, "SHIPPED"))

    def test_ship_refuses_a_unit_already_on_another_order(self):
        """Add-on: a unit born with its order can't be credited to another of the customer's."""
        from Tracker.services.mes.shipping import ship
        mine, theirs = self._order(1)[0], self._order(2)[0]
        unit = Parts.objects.create(tenant=self.tenant_a, ERP_id="S84-1", part_type=self.pt, order=mine,
                                    part_status=PartsStatus.IN_STOCK)
        with self.assertRaises(ValueError):
            ship(tenant=self.tenant_a, user=self.user_a, parts=[unit], customer=self.acme, order=theirs)


class TravelerTests(_Lifecycle):

    def test_a_finished_orders_last_step_reads_completed(self):
        """12."""
        wo = self._wo(1)
        Parts.objects.filter(work_order=wo).update(part_status=PartsStatus.SHIPPED, step=self.s2)
        r = self.client.get(f"/api/WorkOrders/{wo.id}/step_history/")
        self.assertEqual(r.status_code, 200, r.content)
        statuses = {s["step_name"]: s["status"] for s in r.json()["step_history"]}
        self.assertEqual(statuses.get("Ship84"), "COMPLETED", statuses)
