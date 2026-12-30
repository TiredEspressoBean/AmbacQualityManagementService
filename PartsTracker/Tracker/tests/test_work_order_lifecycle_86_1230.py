"""Work-order lifecycle round 2: a job ended short leaves its shortfall owed; one reading
of what a job covers (its good target, 0 meaning 0); one recheck of the order's status
from every path, never over a status set by hand; a split carries its status, its
components and an exact undo; no work for an RFI; a finished job's record stays;
receiving-inspection readings are the inspector's; a new build's routing is never a
rework route; started work shows its order In progress; a unit on a job of its own order
with no line counts on the Shipping card."""
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from Tracker.models import (
    Companies, OrderLine, Orders, OrdersStatus, Parts, PartsStatus, PartTypes, Processes, ProcessStatus,
    ProcessStep, StepExecution, Steps, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase


class _Lifecycle(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.pt = PartTypes.objects.create(tenant=t, name="Inj86", ID_prefix="J")
        self.process = Processes.objects.create(tenant=t, name="P86", part_type=self.pt,
                                                status=ProcessStatus.APPROVED)
        self.s1 = Steps.objects.create(tenant=t, name="Turn86", part_type=self.pt)
        self.ship_step = Steps.objects.create(tenant=t, name="Ship86", part_type=self.pt, step_type="TERMINAL",
                                              is_terminal=True, terminal_status="SHIPPED")
        ProcessStep.objects.create(process=self.process, step=self.s1, order=1, is_entry_point=True)
        ProcessStep.objects.create(process=self.process, step=self.ship_step, order=2)
        self.acme = Companies.objects.create(tenant=t, name="Lakes 86", is_customer=True)
        self.grant_tenant_permissions(self.user_a, t, [
            'view_workorder', 'change_workorder', 'add_workorder', 'delete_workorder', 'cancel_workorder',
            'view_parts', 'view_orders', 'view_orderline', 'change_orderline', 'add_orderline',
            'full_tenant_access'])
        self.authenticate_as(self.user_a, t)

    def _order(self, qty, status=OrdersStatus.IN_PROGRESS, name=None):
        o = Orders.objects.create(tenant=self.tenant_a, name=name or f"O86-{qty}", company=self.acme,
                                  order_status=status)
        line = OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt,
                                        quantity=qty, due_date=timezone.localdate() + timedelta(days=9))
        return o, line

    def _wo(self, qty, **kw):
        from Tracker.services.mes.work_order import plan_work_order
        return plan_work_order(tenant=self.tenant_a, process=self.process, quantity=qty, auto_explode=False, **kw)

    def _units(self, wo):
        return list(Parts.objects.filter(work_order=wo).order_by("ERP_id"))

    def _start(self, part):
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=part.step, visit_number=1,
                                     status="IN_PROGRESS", started_at=timezone.now())
        Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.IN_PROGRESS)


class EndedShortTests(_Lifecycle):

    def test_a_job_that_ends_short_leaves_its_shortfall_owed(self):
        """1: completed by its last unit ending, one scrapped and not made up."""
        from Tracker.services.mes.work_order import cascade_order_status
        o, line = self._order(2)
        wo = self._wo(2, related_order=o, order_line=line)
        a, b = self._units(wo)
        Parts.objects.filter(pk=a.pk).update(part_status=PartsStatus.SHIPPED)
        Parts.objects.filter(pk=b.pk).update(part_status=PartsStatus.SCRAPPED)
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        wo.refresh_from_db()
        cascade_order_status(wo)
        line.refresh_from_db()
        o.refresh_from_db()
        self.assertEqual((line.planned_quantity, line.remaining_quantity), (1, 1))
        self.assertNotEqual(o.order_status, OrdersStatus.COMPLETED)

    def test_a_target_of_zero_is_zero(self):
        """9: read as 0, not as the quantity."""
        from Tracker.services.mes.makeup import work_order_shortfall
        wo = self._wo(2)
        WorkOrder.objects.filter(pk=wo.pk).update(target_good_quantity=0)
        wo.refresh_from_db()
        Parts.objects.filter(pk=self._units(wo)[0].pk).update(part_status=PartsStatus.SCRAPPED)
        self.assertEqual(work_order_shortfall(wo)['shortfall'], 0)

    def test_raising_a_short_close_target_raises_what_it_covers(self):
        """2: the receiving job's good target goes up with its quantity."""
        from Tracker.services.mes.work_order import short_close_work_order
        o, line = self._order(4)
        wo = self._wo(3, related_order=o, order_line=line)
        other = self._wo(1, related_order=o, order_line=line)
        done, moved, scrap = self._units(wo)
        Parts.objects.filter(pk=done.pk).update(part_status=PartsStatus.SHIPPED)
        short_close_work_order(wo, reason="cut", user=self.user_a, dispositions={
            str(moved.id): {'action': 'MOVE', 'target_work_order': str(other.id)},
            str(scrap.id): {'action': 'SCRAP'}}, return_shortfall=False, raise_targets={str(other.id): True})
        other.refresh_from_db()
        self.assertEqual((other.quantity, other.target_good_quantity), (2, 2))


class OrderStatusTests(_Lifecycle):

    def test_starting_a_job_shows_its_order_in_progress(self):
        """N2."""
        from Tracker.services.mes.work_order import mark_started
        o, line = self._order(1, status=OrdersStatus.PENDING)
        wo = self._wo(1, related_order=o, order_line=line)
        mark_started(wo)
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.IN_PROGRESS)

    def test_a_status_set_by_hand_is_never_overwritten(self):
        """4: everything delivered, but the order is on hold by hand."""
        from Tracker.services.mes.work_order import cascade_order_status
        o, line = self._order(1, status=OrdersStatus.ON_HOLD)
        wo = self._wo(1, related_order=o, order_line=line)
        Parts.objects.filter(work_order=wo).update(part_status=PartsStatus.SHIPPED)
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        wo.refresh_from_db()
        cascade_order_status(wo)
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.ON_HOLD)

    def test_accepting_a_short_on_the_line_completes_the_order_and_a_new_line_reopens_it(self):
        """6: the line side rechecks too."""
        from Tracker.services.mes.work_order import cascade_order_status
        o, line = self._order(2)
        wo = self._wo(2, related_order=o, order_line=line)
        a, b = self._units(wo)
        Parts.objects.filter(pk=a.pk).update(part_status=PartsStatus.SHIPPED)
        Parts.objects.filter(pk=b.pk).update(part_status=PartsStatus.SCRAPPED)
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        wo.refresh_from_db()
        cascade_order_status(wo)
        r = self.client.patch(f"/api/OrderLines/{line.id}/", {"quantity": 1}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.COMPLETED)
        r = self.client.post("/api/OrderLines/", {"order": str(o.id), "line_number": 2, "part_type": str(self.pt.id),
                                                  "quantity": 1, "fulfilment": "NEW_BUILD"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.IN_PROGRESS)


class RfiTests(_Lifecycle):

    def test_no_work_is_made_for_an_rfi(self):
        """7: plan_work_order itself, and the form with no units."""
        o, _line = self._order(1, status=OrdersStatus.RFI)
        with self.assertRaises(ValueError):
            self._wo(1, related_order=o)
        r = self.client.post("/api/WorkOrders/", {"ERP_id": "WO-86rfi", "quantity": 0,
                                                  "process": str(self.process.id), "related_order": str(o.id)},
                             format="json")
        self.assertEqual(r.status_code, 400, r.content)


class SetQuantityTests(_Lifecycle):

    def test_zero_cancels_and_names_the_units_left_in_work(self):
        """3."""
        wo = self._wo(3)
        started = self._units(wo)[0]
        self._start(started)
        r = self.client.post(f"/api/WorkOrders/{wo.id}/set_quantity/", {"quantity": 0}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["cancelled"], r.json()["units_in_work"]), (2, [started.ERP_id]))


class DeleteTests(_Lifecycle):

    def test_a_finished_job_cant_be_deleted(self):
        """5."""
        wo = self._wo(1)
        Parts.objects.filter(work_order=wo).update(part_status=PartsStatus.SHIPPED)
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        r = self.client.delete(f"/api/WorkOrders/{wo.id}/")
        self.assertEqual(r.status_code, 400, r.content)


class ReleaseTests(_Lifecycle):

    def test_an_ended_job_isnt_released(self):
        """Outside item: no override reason makes it so."""
        from Tracker.services.mes.release import ReleaseBlocked, release_work_order
        wo = self._wo(1)
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.CANCELLED)
        wo.refresh_from_db()
        with self.assertRaises(ReleaseBlocked):
            release_work_order(wo, self.user_a, override_reason="please")


class SplitTests(_Lifecycle):

    def test_a_split_of_started_units_reads_in_progress_and_undo_brings_it_back(self):
        """8."""
        from Tracker.services.mes.work_order import split_work_order, undo_split
        wo = self._wo(3)
        first = self._units(wo)[0]
        self._start(first)
        child = split_work_order(wo, reason="OPERATION", actor=self.user_a, new_erp_id="WO-86c",
                                 part_ids=[first.id])
        child.refresh_from_db()
        wo.refresh_from_db()
        self.assertEqual((child.workorder_status, wo.workorder_status),
                         (WorkOrderStatus.IN_PROGRESS, WorkOrderStatus.PENDING))
        undo_split(child, self.user_a)
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, WorkOrderStatus.IN_PROGRESS)

    def test_undo_gives_back_exactly_what_the_split_took(self):
        """12: a target smaller than the units moved."""
        from Tracker.services.mes.work_order import split_work_order, undo_split
        wo = self._wo(3)
        WorkOrder.objects.filter(pk=wo.pk).update(target_good_quantity=1)
        wo.refresh_from_db()
        child = split_work_order(wo, reason="QUANTITY", actor=self.user_a, new_erp_id="WO-86u", quantity=2)
        undo_split(child, self.user_a)
        wo.refresh_from_db()
        self.assertEqual(wo.target_good_quantity, 1)

    def test_an_assemblys_split_takes_its_share_of_the_components(self):
        """11: split proportionally, the share pegged to the split-off job."""
        from Tracker.services.mes.work_order import split_work_order
        cpt = PartTypes.objects.create(tenant=self.tenant_a, name="Noz86", ID_prefix="N")
        cproc = Processes.objects.create(tenant=self.tenant_a, name="NozP86", part_type=cpt,
                                         status=ProcessStatus.APPROVED)
        ProcessStep.objects.create(process=cproc, step=Steps.objects.create(tenant=self.tenant_a, name="NozOp86",
                                                                           part_type=cpt), order=1, is_entry_point=True)
        asm = self._wo(4)
        from Tracker.services.mes.work_order import plan_work_order
        comp = plan_work_order(tenant=self.tenant_a, process=cproc, quantity=8, auto_explode=False)
        WorkOrder.objects.filter(pk=comp.pk).update(pegged_to_workorder=asm)
        child = split_work_order(asm, reason="QUANTITY", actor=self.user_a, new_erp_id="WO-86a", quantity=1)
        share = WorkOrder.objects.get(pegged_to_workorder=child)
        comp.refresh_from_db()
        self.assertEqual((share.quantity, comp.quantity), (2, 6))


class ShipTests(_Lifecycle):

    def test_a_unit_on_another_orders_job_cant_ship_against_this_one(self):
        """10: its order read through its job."""
        from Tracker.services.mes.shipping import ship
        mine, _ = self._order(1, name="O86-mine")
        theirs, _ = self._order(1, name="O86-theirs")
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-86s", quantity=1, process=self.process,
                                      related_order=mine)
        unit = Parts.objects.create(tenant=self.tenant_a, ERP_id="S86-1", part_type=self.pt, work_order=wo,
                                    step=self.ship_step, part_status=PartsStatus.PENDING)
        with self.assertRaises(ValueError):
            ship(tenant=self.tenant_a, user=self.user_a, parts=[unit], customer=self.acme, order=theirs)

    def test_a_unit_on_a_job_of_its_order_with_no_line_counts_on_the_shipping_card(self):
        """N3: the card, on-time delivery and the order page agree."""
        from Tracker.services.mes.order_book import order_detail
        from Tracker.services.mes.shipping import delivery_performance, order_shipping
        o, line = self._order(1)
        OrderLine.objects.filter(pk=line.pk).update(fulfilment='REPAIR_RETURN')
        teardown = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="TD-86", quantity=0, related_order=o)
        from Tracker.models import CustomerShipment
        shipment = CustomerShipment.objects.create(tenant=self.tenant_a, customer=self.acme)
        Parts.objects.create(tenant=self.tenant_a, ERP_id="R86-1", part_type=self.pt, order=o, work_order=teardown,
                             step=self.ship_step, part_status=PartsStatus.SHIPPED, customer_shipment=shipment)
        self.assertEqual(order_shipping(o)["lines"][0]["shipped"], order_detail(o, self.user_a).row.progress.shipped)
        self.assertEqual(delivery_performance(self.tenant_a, units=Parts.objects.filter(order=o))["unmeasured"], 0)


class DeliveryRecheckTests(_Lifecycle):

    def test_stock_shipped_against_an_order_completes_it_and_a_void_reopens_it(self):
        """Recheck sibling: a delivery that ends no job of the order still decides it."""
        from Tracker.services.mes.shipping import ship, void_shipment
        from Tracker.services.reman.core_part import create_core
        from Tracker.services.reman.rebuild_execution import complete_rebuild
        o, line = self._order(1, name="X86")
        OrderLine.objects.filter(pk=line.pk).update(fulfilment='EXCHANGE')
        td = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="TD-X86", quantity=0, related_order=o)
        core = create_core(tenant=self.tenant_a, core_type=self.pt, customer=self.acme, fulfilment_mode='EXCHANGE',
                           order=o, work_order=td, status='IN_REBUILD', received_by=self.user_a,
                           received_date=timezone.localdate())
        core = complete_rebuild(core, self.user_a)
        core.refresh_from_db()
        shipment = ship(tenant=self.tenant_a, user=self.user_a, parts=[core.part], customer=self.acme, order=o)
        o.refresh_from_db()
        self.assertEqual(o.order_status, OrdersStatus.COMPLETED)
        void_shipment(shipment, user=self.user_a, reason="wrong unit")
        o.refresh_from_db()
        self.assertNotEqual(o.order_status, OrdersStatus.COMPLETED)


class DealTests(_Lifecycle):

    def _core(self, order, mode, wo):
        from Tracker.services.reman.core_part import create_core
        return create_core(tenant=self.tenant_a, core_type=self.pt, customer=self.acme, fulfilment_mode=mode,
                           order=order, work_order=wo, status='IN_REBUILD', received_by=self.user_a,
                           received_date=timezone.localdate())

    def test_a_mixed_orders_repair_cores_go_to_its_repair_line(self):
        """N4: not to the new-build line of the same part type."""
        from Tracker.services.mes.shipping import order_shipping
        o, build = self._order(3, name="M86")
        repair = OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=2, part_type=self.pt,
                                          quantity=1, fulfilment='REPAIR_RETURN')
        td = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="TD-M86", quantity=0)
        core = self._core(o, 'REPAIR_RETURN', td)
        Parts.objects.filter(pk=core.part_id).update(part_status=PartsStatus.SHIPPED)
        build.refresh_from_db()
        repair.refresh_from_db()
        self.assertEqual((build.planned_quantity, repair.planned_quantity), (0, 1))
        shipped = {str(r["line_id"]): r["shipped"] for r in order_shipping(o)["lines"]}
        self.assertEqual((shipped[str(build.id)], shipped[str(repair.id)]), (0, 1))

    def test_a_shop_that_never_sets_fulfilment_still_counts_its_cores(self):
        """N4: no repair line — the cores go to the default new-build line, as before."""
        o, line = self._order(1, name="D86")
        td = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="TD-D86", quantity=0)
        self._core(o, 'REPAIR_RETURN', td)
        line.refresh_from_db()
        self.assertEqual(line.planned_quantity, 1)


class ShortCloseMoveTests(_Lifecycle):

    def test_a_unit_moved_and_raised_onto_the_same_line_is_covered_once(self):
        """N5: its coverage moves with it."""
        from Tracker.services.mes.work_order import short_close_work_order, split_work_order
        o, line = self._order(4)
        wo = self._wo(4, related_order=o, order_line=line)
        done, moved, kept, scrap = self._units(wo)
        child = split_work_order(wo, reason="OPERATION", actor=self.user_a, new_erp_id="WO-86m", part_ids=[kept.id])
        Parts.objects.filter(pk=done.pk).update(part_status=PartsStatus.SHIPPED)
        wo.refresh_from_db()
        short_close_work_order(wo, reason="cut", user=self.user_a, dispositions={
            str(moved.id): {'action': 'MOVE', 'target_work_order': str(child.id)},
            str(scrap.id): {'action': 'SCRAP'}}, return_shortfall=True, raise_targets={str(child.id): True})
        line.refresh_from_db()
        # 1 built + 2 on the child (kept, moved) = 3 covered; the scrapped one is owed again.
        self.assertEqual((line.planned_quantity, line.remaining_quantity), (3, 1))


class ShippedOverflowTests(_Lifecycle):

    def test_a_shipped_unit_with_no_room_on_its_line_still_counts(self):
        """Rule 2: over-delivery on its line, never dropped — card total = page total."""
        from Tracker.services.mes.order_book import order_detail
        from Tracker.services.mes.shipping import order_shipping
        from Tracker.services.reman.core_part import create_core
        o, line = self._order(1, name="OV86")
        OrderLine.objects.filter(pk=line.pk).update(fulfilment='REPAIR_RETURN')
        self._wo(1, related_order=o, order_line=line)   # a new unit built for the repair line
        td = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="TD-OV86", quantity=0)
        core = create_core(tenant=self.tenant_a, core_type=self.pt, customer=self.acme,
                           fulfilment_mode='REPAIR_RETURN', order=o, work_order=td, status='IN_REBUILD',
                           received_by=self.user_a, received_date=timezone.localdate())
        Parts.objects.filter(pk=core.part_id).update(part_status=PartsStatus.SHIPPED)
        card = sum(r["shipped"] for r in order_shipping(o)["lines"])
        self.assertEqual((card, order_detail(o, self.user_a).row.progress.shipped), (1, 1))

    def test_a_new_build_on_a_repair_line_is_shown_not_refused(self):
        """The line's mismatch warning names the job."""
        from Tracker.services.mes.order_line import fulfilment_warning
        o, line = self._order(1, name="W86")
        OrderLine.objects.filter(pk=line.pk).update(fulfilment='REPAIR_RETURN')
        wo = self._wo(1, related_order=o, order_line=line)
        line.refresh_from_db()
        self.assertIn(wo.ERP_id, fulfilment_warning(line) or "")


class BuildRouteTests(_Lifecycle):

    def test_a_rework_route_doesnt_make_new_build_ambiguous(self):
        """N1: new build chooses among non-remanufactured routes only."""
        from Tracker.services.mes.order_line import plan_order_line
        rework = Processes.objects.create(tenant=self.tenant_a, name="R86", part_type=self.pt,
                                          status=ProcessStatus.APPROVED, is_remanufactured=True)
        ProcessStep.objects.create(process=rework, step=Steps.objects.create(
            tenant=self.tenant_a, name="Redo86", part_type=self.pt), order=1, is_entry_point=True)
        _o, line = self._order(1)
        wo = plan_order_line(line, user=self.user_a)
        self.assertEqual(wo.process_id, self.process.id)


class ReceivingInspectionGateTests(TenantTestCase):

    def test_recording_a_lots_readings_needs_the_inspector_permission(self):
        """Receiving staff may receive a lot; its inspection result is the inspector's."""
        from Tracker.models import Material, MaterialLot
        bar = Material.objects.create(tenant=self.tenant_a, name="Bar 86", unit_of_measure="KG")
        lot = MaterialLot.objects.create(tenant=self.tenant_a, lot_number="BAR-86", material=bar,
                                         quantity=Decimal(10), quantity_remaining=Decimal(10),
                                         unit_of_measure="KG", status="AWAITING_INSPECTION", received_date=date.today())
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_materiallot', 'add_materiallot', 'change_materiallot', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        for action, body in (("record_bulk", {"defectives_found": 0}), ("record_units", {"units": []}),
                             ("record_inspection", {"measurements": []}), ("open_inspection", {})):
            with self.subTest(action):
                r = self.client.post(f"/api/MaterialLots/{lot.id}/{action}/", body, format="json")
                self.assertEqual(r.status_code, 403, r.content)
