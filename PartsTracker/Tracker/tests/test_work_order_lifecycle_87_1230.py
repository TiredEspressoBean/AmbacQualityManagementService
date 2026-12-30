"""Work-order lifecycle round 3: a reman order reads its cores as work and completes when
they're done with (and a mixed order not before); a job moved to another order leaves the
old order's line and both orders recheck; every way a job is made or deleted rechecks;
a held job never started is no work; started units moved onto a job make it in progress;
a split takes, and its undo gives back, exactly the target it moved; no work for a
cancelled order; a line added later is new demand."""
from datetime import timedelta

from django.utils import timezone

from Tracker.models import (
    OrderLine, Orders, OrdersStatus, Parts, PartsStatus, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.test_work_order_lifecycle_86_1230 import _Lifecycle


class _Reman(_Lifecycle):

    def _core(self, order, mode, status='RECEIVED'):
        from Tracker.services.reman.core_part import create_core
        td = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id=f"TD-{order.name}-{mode}", quantity=0)
        return create_core(tenant=self.tenant_a, core_type=self.pt, customer=self.acme, fulfilment_mode=mode,
                           order=order, work_order=td, status=status, received_by=self.user_a,
                           received_date=timezone.localdate())


class RemanOrderStatusTests(_Reman):

    def test_a_reman_orders_core_being_worked_reads_in_progress(self):
        """1 (N6)."""
        from Tracker.services.reman.core_part import sync_part_status
        from Tracker.models import Core
        o, line = self._order(1, status=OrdersStatus.PENDING, name="N6a")
        OrderLine.objects.filter(pk=line.pk).update(fulfilment='REPAIR_RETURN')
        core = self._core(o, 'REPAIR_RETURN')
        Core.objects.filter(pk=core.pk).update(status='IN_DISASSEMBLY')
        core.refresh_from_db()
        sync_part_status(core)
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.IN_PROGRESS)

    def test_an_exchange_order_delivered_from_stock_completes(self):
        """1 (N6): no job of its own."""
        from Tracker.services.mes.shipping import ship
        from Tracker.services.reman.rebuild_execution import complete_rebuild
        o, line = self._order(1, status=OrdersStatus.PENDING, name="N6b")
        OrderLine.objects.filter(pk=line.pk).update(fulfilment='EXCHANGE')
        core = complete_rebuild(self._core(o, 'EXCHANGE', status='IN_REBUILD'), self.user_a)
        core.refresh_from_db()
        ship(tenant=self.tenant_a, user=self.user_a, parts=[core.part], customer=self.acme, order=o)
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.COMPLETED)

    def test_a_mixed_order_doesnt_complete_while_its_repair_cores_are_in_rebuild(self):
        """1 (round 3, C): the new-build line done, the repair line's core still here."""
        from Tracker.services.mes.work_order import cascade_order_status
        o, build = self._order(1, name="N6c")
        OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=2, part_type=self.pt, quantity=1,
                                 fulfilment='REPAIR_RETURN')
        wo = self._wo(1, related_order=o, order_line=build)
        Parts.objects.filter(work_order=wo).update(part_status=PartsStatus.SHIPPED)
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        self._core(o, 'REPAIR_RETURN', status='IN_REBUILD')
        wo.refresh_from_db()
        cascade_order_status(wo)
        o.refresh_from_db()
        self.assertNotEqual(o.order_status, OrdersStatus.COMPLETED)


class JobOrderChangeTests(_Lifecycle):

    def test_moving_a_job_to_another_order_leaves_the_old_line_and_rechecks_both(self):
        """2."""
        first, line = self._order(1, name="J87a")
        second, _ = self._order(1, name="J87b")
        wo = self._wo(1, related_order=first, order_line=line)
        r = self.client.patch(f"/api/WorkOrders/{wo.id}/", {"related_order": str(second.id)}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        wo.refresh_from_db()
        line.refresh_from_db()
        self.assertIsNone(wo.order_line_id)
        self.assertEqual(line.planned_quantity, 0)   # not counted on the old order too

    def test_a_job_cant_move_onto_an_rfi(self):
        """2."""
        first, line = self._order(1, name="J87c")
        rfi, _ = self._order(1, status=OrdersStatus.RFI, name="J87d")
        wo = self._wo(1, related_order=first, order_line=line)
        r = self.client.patch(f"/api/WorkOrders/{wo.id}/", {"related_order": str(rfi.id)}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_a_job_made_with_no_units_reopens_a_completed_order(self):
        """3."""
        o, _ = self._order(1, status=OrdersStatus.COMPLETED, name="J87e")
        r = self.client.post("/api/WorkOrders/", {"ERP_id": "WO-87e", "quantity": 0, "process": str(self.process.id),
                                                  "related_order": str(o.id)}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        o.refresh_from_db()
        self.assertNotEqual(o.order_status, OrdersStatus.COMPLETED)

    def test_deleting_an_orders_last_open_job_completes_it(self):
        """3: everything delivered; the empty job left over goes."""
        from Tracker.services.mes.work_order import cascade_order_status
        o, line = self._order(1, name="J87f")
        done = self._wo(1, related_order=o, order_line=line)
        Parts.objects.filter(work_order=done).update(part_status=PartsStatus.SHIPPED)
        WorkOrder.objects.filter(pk=done.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        empty = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-87f", quantity=0, process=self.process,
                                         related_order=o)
        done.refresh_from_db()
        cascade_order_status(done)
        r = self.client.delete(f"/api/WorkOrders/{empty.id}/")
        self.assertEqual(r.status_code, 204, r.content)
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.COMPLETED)

    def test_no_work_for_a_cancelled_order(self):
        """10: from every path."""
        from Tracker.services.mes.order_line import CannotPlan, plan_order_line
        o, line = self._order(1, status=OrdersStatus.CANCELLED, name="J87g")
        with self.assertRaises(ValueError):
            self._wo(1, related_order=o)
        with self.assertRaises(CannotPlan):
            plan_order_line(line, user=self.user_a)


class HeldAndMovedTests(_Lifecycle):

    def test_a_held_job_never_started_is_no_work(self):
        """4."""
        from Tracker.services.mes.work_order import open_order_status, place_on_hold
        o, line = self._order(1, status=OrdersStatus.PENDING, name="H87a")
        wo = self._wo(1, related_order=o, order_line=line)
        place_on_hold(wo, reason="OTHER", placed_by=self.user_a)
        self.assertEqual(open_order_status(o), OrdersStatus.PENDING)

    def test_started_units_moved_onto_a_job_by_short_close_make_it_in_progress(self):
        """5."""
        from Tracker.services.mes.work_order import short_close_work_order
        wo = self._wo(2)
        target = self._wo(1)
        done, moving = self._units(wo)
        Parts.objects.filter(pk=done.pk).update(part_status=PartsStatus.SHIPPED)
        self._start(moving)
        wo.refresh_from_db()
        short_close_work_order(wo, reason="cut", user=self.user_a, dispositions={
            str(moving.id): {'action': 'MOVE', 'target_work_order': str(target.id)}},
            raise_targets={str(target.id): False})
        target.refresh_from_db()
        self.assertEqual(target.workorder_status, WorkOrderStatus.IN_PROGRESS)


class SplitTargetTests(_Lifecycle):

    def test_a_split_child_owes_no_more_than_the_target_it_took(self):
        """8."""
        from Tracker.services.mes.work_order import split_work_order
        wo = self._wo(3)
        WorkOrder.objects.filter(pk=wo.pk).update(target_good_quantity=1)
        wo.refresh_from_db()
        child = split_work_order(wo, reason="QUANTITY", actor=self.user_a, new_erp_id="WO-87s", quantity=2)
        child.refresh_from_db()
        self.assertEqual(child.good_target, 1)

    def test_undo_gives_back_what_was_taken_not_what_was_added_since(self):
        """6."""
        from Tracker.services.mes.work_order import increase_work_order_quantity, split_work_order, undo_split
        wo = self._wo(4)
        child = split_work_order(wo, reason="QUANTITY", actor=self.user_a, new_erp_id="WO-87u", quantity=2)
        child.refresh_from_db()
        increase_work_order_quantity(child, 3)
        child.refresh_from_db()
        undo_split(child, self.user_a)
        wo.refresh_from_db()
        self.assertEqual(wo.target_good_quantity, 4)

    def test_an_undone_split_cant_be_undone_again(self):
        """Check: archived child."""
        from Tracker.services.mes.work_order import split_work_order, undo_split
        wo = self._wo(2)
        child = split_work_order(wo, reason="QUANTITY", actor=self.user_a, new_erp_id="WO-87d", quantity=1)
        undo_split(child, self.user_a)
        child.refresh_from_db()
        with self.assertRaises(ValueError):
            undo_split(child, self.user_a)


class LineAddedLaterTests(_Lifecycle):

    def test_units_on_a_line_less_job_dont_cover_a_line_added_after_it(self):
        """11."""
        o = Orders.objects.create(tenant=self.tenant_a, name="L87", company=self.acme,
                                  order_status=OrdersStatus.IN_PROGRESS)
        self._wo(1, related_order=o)   # a job of the order, no line yet
        later = OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt,
                                         quantity=1, due_date=timezone.localdate() + timedelta(days=5))
        self.assertEqual(later.remaining_quantity, 1)


class ImportTests(_Lifecycle):

    def test_the_work_order_import_refuses_an_rfi(self):
        """9."""
        import io
        rfi, _ = self._order(1, status=OrdersStatus.RFI, name="I87")
        f = io.BytesIO(f"ERP_id,related_order,process\nWO-87i,{rfi.name},{self.process.name}\n".encode())
        f.name = "import.csv"
        r = self.client.post("/api/WorkOrders/import/", {"file": f, "mode": "upsert"}, format="multipart")
        self.assertFalse(WorkOrder.objects.filter(ERP_id="WO-87i").exists(), r.content)


class MakeupTests(_Lifecycle):

    def test_a_deleted_unit_isnt_counted_alive(self):
        """Check."""
        from Tracker.services.mes.makeup import work_order_shortfall
        wo = self._wo(2)
        Parts.objects.filter(pk=self._units(wo)[0].pk).update(archived=True)
        self.assertEqual(work_order_shortfall(wo)['shortfall'], 1)


class DestroyedForCustomerTests(_Reman):

    def test_a_unit_destroyed_at_the_customers_instruction_fulfils_its_line(self):
        """Q2 (user ruling 12/30): released, destroyed under the order's rule, recorded."""
        from Tracker.models import Core
        from Tracker.services.reman.core import scrap_core
        o, line = self._order(1, name="Q2")
        Orders.objects.filter(pk=o.pk).update(destroy_unreturned_units=True)
        OrderLine.objects.filter(pk=line.pk).update(fulfilment='REPAIR_RETURN')
        core = self._core(o, 'REPAIR_RETURN', status='DECLINED')
        Core.objects.filter(pk=core.pk).update(customer_released_at=timezone.now())
        core.refresh_from_db()
        scrap_core(core, reason="customer won't take it back", user=self.user_a,
                   destruction={'method': 'CRUSHED', 'on': str(timezone.localdate()), 'witness': 'QA'})
        line.refresh_from_db()
        o.refresh_from_db()
        self.assertEqual((line.remaining_quantity, o.order_status), (0, OrdersStatus.COMPLETED))


class CompletedByHandTests(_Lifecycle):

    def test_a_hand_completed_order_stays_completed_until_new_demand(self):
        """Q4 (user ruling 12/30): a void doesn't reopen it; a new line does."""
        from Tracker.services.mes.shipping import ship, void_shipment
        from django.contrib.auth.models import Permission
        from Tracker.models import TenantGroup
        TenantGroup.objects.get(tenant=self.tenant_a, name=f"TestGroup_{self.user_a.username}_{self.tenant_a.slug}") \
            .permissions.add(Permission.objects.get(codename='change_orders'))
        o, line = self._order(2, name="Q4")
        wo = self._wo(2, related_order=o, order_line=line)
        first, _second = self._units(wo)
        Parts.objects.filter(pk=first.pk).update(step=self.ship_step)
        first.refresh_from_db()
        shipment = ship(tenant=self.tenant_a, user=self.user_a, parts=[first], customer=self.acme, order=o)
        r = self.client.patch(f"/api/Orders/{o.id}/", {"order_status": "COMPLETED"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        void_shipment(shipment, user=self.user_a, reason="wrong unit")
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.COMPLETED)
        r = self.client.post("/api/OrderLines/", {"order": str(o.id), "line_number": 2, "part_type": str(self.pt.id),
                                                  "quantity": 1, "fulfilment": "NEW_BUILD"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        o.refresh_from_db()
        self.assertNotEqual(o.order_status, OrdersStatus.COMPLETED)
