"""Customer returns (RMA) of a shipped unit — new work on a known unit, never an
un-shipment (user rulings 2026-11-30)."""
from decimal import Decimal

from django.contrib.auth import get_user_model

from Tracker.models import (
    Companies, CustomerReturn, CustomerShipment, NCR, Orders, OrdersStatus, Parts, PartsStatus,
    PartTypes, Processes, ProcessStep, QuarantineDisposition, StepExecution, Steps, WorkOrder,
    WorkOrderStatus,
)
from Tracker.models.life_tracking import LifeLimitDefinition, LifeTracking
from Tracker.services.qms.customer_return import outcome, receive_return, return_unrepaired
from Tracker.tests.base import TenantTestCase

S = PartsStatus


class _ReturnFixture(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.customer = Companies.objects.create(tenant=t, name="Midwest Fleet", is_customer=True)
        self.pt = PartTypes.objects.create(tenant=t, name="Injector")
        self.build = self._process("Build")
        self.rma_process = self._process("Injector RMA")
        self.order = Orders.objects.create(tenant=t, name="ORD-RMA", company=self.customer,
                                           order_status=OrdersStatus.COMPLETED)
        self.wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-BUILT", quantity=1,
                                           workorder_status=WorkOrderStatus.COMPLETED,
                                           process=self.build, related_order=self.order)
        self.shipment = CustomerShipment.objects.create(tenant=t, customer=self.customer)
        self.shipped = Parts.objects.create(
            tenant=t, ERP_id="INJ-SN-77", part_type=self.pt, work_order=self.wo, order=self.order,
            part_status=S.SHIPPED, customer_shipment=self.shipment)

    def _process(self, name):
        t = self.tenant_a
        proc = Processes.objects.create(tenant=t, name=name, part_type=self.pt, status="APPROVED")
        for i, sname in enumerate(("Inspect", "Test"), start=1):
            step = Steps.objects.create(tenant=t, part_type=self.pt, name=f"{name} {sname}")
            ProcessStep.objects.create(process=proc, step=step, order=i)
        return proc

    def _receive(self, **kw):
        kw.setdefault("process", self.rma_process)
        kw.setdefault("complaint", "Leaks at the return line after 200 h.")
        return receive_return(self.shipped, user=self.user_a, **kw)

    def _decide(self, customer_return, decision):
        from django.utils import timezone
        from Tracker.services.qms.disposition import decide_disposition
        # Containment recorded, as QA does on a Major finding before a decision can close.
        NCR.objects.filter(pk=customer_return.ncr_id).update(
            containment_action="Unit held at the dock on receipt.",
            containment_completed_at=timezone.now(), containment_completed_by=self.user_a)
        d = QuarantineDisposition.objects.get(part=customer_return.returned_part,
                                              ncr=customer_return.ncr)
        return decide_disposition(d, disposition_type=decision, authorized_by=self.user_a,
                                  notes="Bench test within spec; customer declined repair.")


class ReceiveReturnTests(_ReturnFixture):

    def test_a_return_is_new_work_on_the_same_unit_and_the_shipped_row_stands(self):
        cr = self._receive(customer_reference="MF-RMA-301")
        back = cr.returned_part
        self.assertEqual((back.ERP_id, back.part_type_id, back.returned_from_id),
                         (self.shipped.ERP_id, self.pt.id, self.shipped.id))
        self.assertEqual(back.work_order.ERP_id, cr.return_number)
        self.assertEqual(back.work_order.process_id, self.rma_process.id)
        self.assertEqual(back.part_status, S.QUARANTINED)          # held by its NCR
        self.assertIn("Leaks at the return line", cr.ncr.description)
        self.assertEqual((cr.customer, cr.original_shipment, cr.customer_reference),
                         (self.customer, self.shipment, "MF-RMA-301"))
        self.shipped.refresh_from_db()
        self.assertEqual((self.shipped.part_status, self.shipped.work_order_id,
                          self.shipped.customer_shipment_id),
                         (S.SHIPPED, self.wo.id, self.shipment.id))
        self.assertIsNone(outcome(cr))

    def test_it_can_join_an_open_ncr(self):
        from Tracker.services.qms.ncr import raise_ncr_for_parts
        other = Parts.objects.create(tenant=self.tenant_a, ERP_id="INJ-SN-78", part_type=self.pt,
                                     part_status=S.IN_PROGRESS)
        ncr = raise_ncr_for_parts([other], user=self.user_a, description="Same leak, field batch")
        cr = self._receive(ncr=ncr)
        self.assertEqual(cr.ncr_id, ncr.id)

    def test_what_cannot_come_back(self):
        with self.assertRaisesRegex(ValueError, "Say what the customer says"):
            self._receive(complaint="  ")
        other_pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pump")
        wrong = Processes.objects.create(tenant=self.tenant_a, name="Pump build",
                                         part_type=other_pt, status="APPROVED")
        with self.assertRaisesRegex(ValueError, "Choose a process"):
            self._receive(process=wrong)
        stocked = Parts.objects.create(tenant=self.tenant_a, ERP_id="INJ-STK", part_type=self.pt,
                                       part_status=S.IN_STOCK)
        with self.assertRaisesRegex(ValueError, "hasn't shipped"):
            receive_return(stocked, user=self.user_a, process=self.rma_process, complaint="x")
        self._receive()
        with self.assertRaisesRegex(ValueError, "already came back"):
            self._receive()
        self.assertEqual(CustomerReturn.objects.count(), 1)

    def test_the_unit_keeps_its_life_and_its_limit_still_refuses(self):
        """Ruling 2026-11-30: one running total follows the live unit — a returned unit at
        N of an M-cycle limit reads N, and one over its limit is refused at its first start
        on the RMA work order, as before it shipped."""
        from Tracker.services.mes.gates import GateCode, StartRefused, _life_trackings
        from Tracker.services.mes.lifecycle import start_execution
        limit = LifeLimitDefinition.objects.create(
            tenant=self.tenant_a, name="Injection cycles", unit="cycles", unit_label="Cycles",
            is_calendar_based=False, hard_limit=Decimal("1000"))
        LifeTracking.for_object(self.shipped, limit, accumulated=Decimal("1200"))
        cr = self._receive()
        back = cr.returned_part
        [tracking] = list(_life_trackings(back))
        self.assertEqual(tracking.accumulated, Decimal("1200"))
        self.assertEqual(list(_life_trackings(self.shipped)), [])
        visit = StepExecution.objects.create(tenant=self.tenant_a, part=back, step=back.step,
                                             visit_number=1, status="PENDING")
        with self.assertRaises(StartRefused) as ctx:
            start_execution(visit, self.user_a)
        self.assertIn(GateCode.LIFE_LIMIT, [b.code for b in ctx.exception.blockers])


class ReturnOutcomeTests(_ReturnFixture):

    def test_return_to_customer_is_a_decision_on_a_return_only(self):
        from Tracker.services.qms.disposition import decide_disposition
        from Tracker.services.qms.ncr import raise_ncr_for_parts
        other = Parts.objects.create(tenant=self.tenant_a, ERP_id="INJ-SN-90", part_type=self.pt,
                                     part_status=S.IN_PROGRESS)
        ncr = raise_ncr_for_parts([other], user=self.user_a, description="Burr")
        d = QuarantineDisposition.objects.get(part=other, ncr=ncr)
        with self.assertRaisesRegex(ValueError, "customer's returned unit only"):
            decide_disposition(d, disposition_type="RETURN_TO_CUSTOMER", authorized_by=self.user_a)

    def test_returned_unrepaired_on_qas_decision_ends_rma_closed_and_counts_nowhere(self):
        from Tracker.reports.adapters.returned_as_received import build_returned_as_received_context
        from Tracker.reports.adapters.shipment_documents import build_shipment_document_context
        from Tracker.services.mes.shipping import delivery_performance
        otd_before = delivery_performance(self.tenant_a)
        cr = self._receive(customer_reference="MF-RMA-302")
        with self.assertRaisesRegex(ValueError, "QA decides it first"):
            return_unrepaired(cr, user=self.user_a)
        self._decide(cr, "RETURN_TO_CUSTOMER")
        shipment = return_unrepaired(cr, user=self.user_a, carrier="UPS")
        back = Parts.objects.get(pk=cr.returned_part_id)
        self.assertEqual((back.part_status, back.customer_shipment_id), (S.RMA_CLOSED, shipment.id))
        self.assertEqual(shipment.customer, self.customer)
        cr.refresh_from_db()
        self.assertEqual((outcome(cr), cr.status), ("RETURNED_UNREPAIRED", "CLOSED"))
        self.assertEqual(delivery_performance(self.tenant_a), otd_before)
        # The decision is carried out: closed with the return, so the NCR can close.
        decision = QuarantineDisposition.objects.get(part=back, disposition_type="RETURN_TO_CUSTOMER")
        self.assertEqual(decision.current_state, "CLOSED")
        # No CoC for it; the returned-as-received note says what happened.
        coc = build_shipment_document_context(shipment, self.tenant_a, certifiable_only=True)
        self.assertEqual(coc.items, [])
        note = build_returned_as_received_context(shipment, self.tenant_a, self.user_a)
        [unit] = note.units
        self.assertEqual((unit.serial, unit.our_reference, unit.reference),
                         ("INJ-SN-77", cr.return_number, "MF-RMA-302"))
        self.assertIn("Customer reported: Leaks", unit.findings[0])
        self.shipped.refresh_from_db()
        self.assertEqual(self.shipped.part_status, S.SHIPPED)

    def test_shipped_again_goes_to_the_customer_and_is_not_a_new_delivery(self):
        from Tracker.services.mes.shipping import delivery_performance, order_shipping, ship
        cr = self._receive()
        before = order_shipping(self.order)
        otd_before = delivery_performance(self.tenant_a)
        Parts.objects.filter(pk=cr.returned_part_id).update(part_status=S.IN_STOCK)
        QuarantineDisposition.objects.filter(part=cr.returned_part).update(current_state="CLOSED")
        shipment = ship(tenant=self.tenant_a, user=self.user_a,
                        parts=[Parts.objects.get(pk=cr.returned_part_id)])
        self.assertEqual(shipment.customer, self.customer)
        cr.refresh_from_db()
        self.assertEqual(outcome(cr), "SHIPPED_AGAIN")
        self.assertEqual(delivery_performance(self.tenant_a), otd_before)
        self.assertEqual(order_shipping(self.order), before)

    def test_reworked_into_stock_closes_it_into_stock_and_it_ships_from_the_board(self):
        """The real Rework decision, then the unit into stock: the return closes Into
        stock on that event, and the unit is on the shipping board under its customer
        (Gap 1, 2026-11-30)."""
        from Tracker.services.mes.part_status import correct_status
        from Tracker.services.mes.shipping import ready_to_ship
        cr = self._receive()
        self._decide(cr, "REWORK")
        back = Parts.objects.get(pk=cr.returned_part_id)
        self.assertEqual(back.part_status, S.REWORK_NEEDED)
        cr.refresh_from_db()
        self.assertEqual(cr.status, "OPEN")
        # Reworked and re-inspected (its decision closed, the unit back at work), then
        # booked into stock.
        QuarantineDisposition.objects.filter(part=back).update(current_state="CLOSED")
        Parts.objects.filter(pk=back.pk).update(part_status=S.IN_PROGRESS)
        [r] = correct_status(self.tenant_a.id, [back.pk], S.IN_STOCK, reason="rework passed",
                             user=self.user_a)
        self.assertTrue(r.ok, r.error)
        cr.refresh_from_db()
        self.assertEqual((cr.status, cr.outcome), ("CLOSED", "TO_STOCK"))
        group = next(g for g in ready_to_ship(self.tenant_a)
                     if any(p["id"] == str(back.pk) for p in g["parts"]))
        self.assertEqual(group["customer_name"], "Midwest Fleet")

    def test_a_unit_returned_unrepaired_can_come_back_again(self):
        cr = self._receive()
        self._decide(cr, "RETURN_TO_CUSTOMER")
        return_unrepaired(cr, user=self.user_a)
        first = Parts.objects.get(pk=cr.returned_part_id)
        again = receive_return(first, user=self.user_a, process=self.rma_process,
                               complaint="Still leaks.")
        self.assertEqual(again.returned_part.returned_from_id, first.pk)
        self.assertEqual(again.original_part_id, first.pk)

    def test_the_shipment_a_returned_unit_left_on_stands(self):
        from Tracker.services.mes.shipping import void_shipment
        self._receive()
        with self.assertRaisesRegex(ValueError, "came back as a return"):
            void_shipment(self.shipment, user=self.user_a, reason="mistake")
        self.shipped.refresh_from_db()
        self.assertEqual(self.shipped.part_status, S.SHIPPED)

    def test_voiding_the_unrepaired_shipment_holds_it_again_and_reopens_the_return(self):
        from Tracker.services.mes.shipping import void_shipment
        cr = self._receive()
        self._decide(cr, "RETURN_TO_CUSTOMER")
        shipment = return_unrepaired(cr, user=self.user_a)
        void_shipment(shipment, user=self.user_a, reason="the truck didn't come")
        back = Parts.objects.get(pk=cr.returned_part_id)
        self.assertEqual(back.part_status, S.QUARANTINED)
        cr.refresh_from_db()
        self.assertEqual((cr.status, cr.outcome), ("OPEN", ""))
        self.assertTrue(StepExecution.objects.filter(part=back, step=back.step,
                                                     exited_at__isnull=True).exists())
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import RecordEdit
        self.assertTrue(RecordEdit.objects.filter(
            content_type=ContentType.objects.get_for_model(Parts), object_id=back.pk,
            field_name="part_status", old_value=S.RMA_CLOSED, new_value=S.QUARANTINED).exists())
        # …and it can be sent back for real.
        return_unrepaired(cr, user=self.user_a)
        back.refresh_from_db()
        self.assertEqual(back.part_status, S.RMA_CLOSED)

    def test_the_receipt_failure_leaves_the_rma_steps_yield_alone(self):
        """Ruling 2026-11-30: the receipt FAIL is a field failure, not the step's own —
        kept out of first-pass yield."""
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            "view_parttypes", "view_qualityreports", "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.get(f"/api/PartTypes/{self.pt.id}/quality-summary/")
        self.assertEqual(r.status_code, 200, r.content)
        before = r.json()
        cr = self._receive()
        self.assertEqual(cr.receipt_report.status, "FAIL")
        r = self.client.get(f"/api/PartTypes/{self.pt.id}/quality-summary/")
        self.assertEqual(r.status_code, 200, r.content)
        after = r.json()
        self.assertEqual((after["reports"], after["fpy_trend"]), (before["reports"], before["fpy_trend"]))

    def test_without_containment_the_unit_still_goes_and_qa_closes_the_decision(self):
        from Tracker.services.qms.disposition import decide_disposition
        cr = self._receive()
        d = QuarantineDisposition.objects.get(part=cr.returned_part, ncr=cr.ncr)
        decide_disposition(d, disposition_type="RETURN_TO_CUSTOMER", authorized_by=self.user_a)
        return_unrepaired(cr, user=self.user_a)
        d.refresh_from_db()
        self.assertNotEqual(d.current_state, "CLOSED")   # QA closes it, containment first
        cr.refresh_from_db()
        self.assertEqual(cr.outcome, "RETURNED_UNREPAIRED")
        with self.assertRaises(ValueError):              # and nothing re-decides it to scrap
            decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user_a)

    def test_a_unit_shipped_by_hand_without_a_shipment_can_come_back(self):
        """Review 2026-11-30: a Ship step completed by hand leaves no shipment record."""
        Parts.objects.filter(pk=self.shipped.pk).update(customer_shipment=None)
        self.shipped.refresh_from_db()
        cr = self._receive()
        self.assertIsNone(cr.original_shipment)
        self.assertEqual(cr.customer, self.customer)   # from its order

    def test_taken_back_out_of_stock_the_return_opens_again(self):
        from Tracker.services.mes.part_status import correct_status
        cr = self._receive()
        back = cr.returned_part
        QuarantineDisposition.objects.filter(part=back).update(current_state="CLOSED")
        Parts.objects.filter(pk=back.pk).update(part_status=S.IN_PROGRESS)
        [r] = correct_status(self.tenant_a.id, [back.pk], S.IN_STOCK, reason="recount",
                             user=self.user_a)
        self.assertTrue(r.ok, r.error)
        cr.refresh_from_db()
        self.assertEqual(cr.status, "CLOSED")
        # Stocking completed the work order; no unit goes back to work on an ended order
        # (batch 37 item 9), so it is reopened first.
        [r] = correct_status(self.tenant_a.id, [back.pk], S.PENDING, reason="recount",
                             user=self.user_a)
        self.assertFalse(r.ok)
        WorkOrder.objects.filter(pk=cr.work_order_id).update(workorder_status="IN_PROGRESS")
        [r] = correct_status(self.tenant_a.id, [back.pk], S.PENDING, reason="recount",
                             user=self.user_a)
        self.assertTrue(r.ok, r.error)
        cr.refresh_from_db()
        self.assertEqual(cr.status, "OPEN")

    def test_an_open_returns_work_order_is_not_cancelled(self):
        from Tracker.services.mes.work_order import cancel_work_order
        cr = self._receive()
        with self.assertRaisesRegex(ValueError, "still open; its NCR decides"):
            cancel_work_order(cr.work_order)

    def test_a_return_finished_on_a_completed_route_waits_on_the_board_and_ships(self):
        """Ruling 2026-11-30 (C): any approved process may be picked; a returned unit its
        route ends COMPLETED ships like finished stock, under its customer, and the return
        closes Shipped again. A unit that isn't a return is unchanged."""
        from Tracker.services.mes.shipping import ready_to_ship, ship, shippable
        cr = self._receive()
        back = cr.returned_part
        QuarantineDisposition.objects.filter(part=back).update(current_state="CLOSED")
        Parts.objects.filter(pk=back.pk).update(part_status=S.COMPLETED)   # route finished
        back.refresh_from_db()
        self.assertIsNone(shippable(back))
        group = next(g for g in ready_to_ship(self.tenant_a)
                     if any(p["id"] == str(back.pk) for p in g["parts"]))
        self.assertEqual(group["customer_name"], "Midwest Fleet")
        ship(tenant=self.tenant_a, user=self.user_a, parts=[back])
        cr.refresh_from_db()
        self.assertEqual((cr.status, cr.outcome), ("CLOSED", "SHIPPED_AGAIN"))
        plain = Parts.objects.create(tenant=self.tenant_a, ERP_id="DONE-1", part_type=self.pt,
                                     part_status=S.COMPLETED, order=self.order)
        self.assertEqual(shippable(plain), "already completed")
        self.assertFalse(any(p["id"] == str(plain.pk)
                             for g in ready_to_ship(self.tenant_a) for p in g["parts"]))

    def _worked(self, cr):
        """The returned unit worked: its decision carried out and closed, back at work."""
        back = cr.returned_part
        QuarantineDisposition.objects.filter(part=back).update(current_state="CLOSED")
        Parts.objects.filter(pk=back.pk).update(part_status=S.IN_PROGRESS)
        back.refresh_from_db()
        return back

    def test_the_import_follows_the_unit(self):
        """One rule (follow): into stock closes Into stock, stock to awaiting pickup leaves it
        closed (the review found the import reopening it), back to work opens it."""
        import io
        cr = self._receive()
        back = self._worked(cr)
        self.authenticate_superuser(self.tenant_a)

        def upload(status):
            f = io.BytesIO(f"id,part_status\n{back.id},{status}".encode()); f.name = "p.csv"
            r = self.client.post("/api/Parts/import/", {"file": f, "mode": "update"}, format="multipart")
            self.assertEqual(r.json()["summary"]["errors"], 0, r.content)
            cr.refresh_from_db()
            return cr.status, cr.outcome

        self.assertEqual(upload("IN_STOCK"), ("CLOSED", "TO_STOCK"))
        self.assertEqual(upload("AWAITING_PICKUP"), ("CLOSED", "TO_STOCK"))

    def test_a_hold_on_a_stocked_return_changes_nothing(self):
        from Tracker.services.mes.part_status import correct_status, hold_parts, release_parts
        cr = self._receive()
        back = self._worked(cr)
        [r] = correct_status(self.tenant_a.id, [back.pk], S.IN_STOCK, reason="booked in",
                             user=self.user_a)
        self.assertTrue(r.ok, r.error)
        cr.refresh_from_db()
        closed_at = cr.closed_at
        for act in (hold_parts, release_parts):
            [r] = act(self.tenant_a.id, [back.pk], reason="label check", user=self.user_a)
            self.assertTrue(r.ok, r.error)
            cr.refresh_from_db()
            self.assertEqual((cr.status, cr.outcome, cr.closed_at), ("CLOSED", "TO_STOCK", closed_at))

    def test_another_open_decision_goes_first(self):
        from Tracker.services.qms.ncr import raise_ncr_for_parts
        cr = self._receive()
        self._decide(cr, "RETURN_TO_CUSTOMER")
        raise_ncr_for_parts([cr.returned_part], user=self.user_a, description="Cracked body found")
        with self.assertRaisesRegex(ValueError, "another decision still open"):
            return_unrepaired(cr, user=self.user_a)

    def test_voiding_a_finished_returns_shipment_puts_it_back_finished(self):
        from Tracker.services.mes.shipping import ship, void_shipment
        cr = self._receive()
        back = self._worked(cr)
        Parts.objects.filter(pk=back.pk).update(part_status=S.COMPLETED)   # route ended
        WorkOrder.objects.filter(pk=cr.work_order_id).update(workorder_status=WorkOrderStatus.COMPLETED)
        back.refresh_from_db()
        shipment = ship(tenant=self.tenant_a, user=self.user_a, parts=[back])
        void_shipment(shipment, user=self.user_a, reason="wrong box")
        back.refresh_from_db()
        cr.refresh_from_db()
        self.assertEqual(back.part_status, S.COMPLETED)
        self.assertEqual(cr.status, "OPEN")              # it waits on the board again
        self.assertEqual(WorkOrder.objects.get(pk=cr.work_order_id).workorder_status,
                         WorkOrderStatus.COMPLETED)

    def test_a_finished_return_with_an_open_decision_does_not_ship(self):
        from Tracker.services.mes.shipping import ready_to_ship, shippable
        cr = self._receive()
        self._decide(cr, "REWORK")                        # a real decision, left open
        Parts.objects.filter(pk=cr.returned_part_id).update(part_status=S.COMPLETED)
        back = Parts.objects.get(pk=cr.returned_part_id)
        self.assertIn("open disposition", shippable(back) or "")
        self.assertFalse(any(p["id"] == str(back.pk)
                             for g in ready_to_ship(self.tenant_a) for p in g["parts"]))

    def test_the_receipt_stays_out_of_the_dashboards_per_step_figures(self):
        self.authenticate_superuser(self.tenant_a)
        urls = ("/api/dashboard/quality-rates/", "/api/dashboard/defects-by-process/")
        before = [self.client.get(u).json() for u in urls]
        self._receive()
        self.assertEqual([self.client.get(u).json() for u in urls], before)

    def test_return_unrepaired_refuses_a_held_unit(self):
        cr = self._receive()
        self._decide(cr, "RETURN_TO_CUSTOMER")
        Parts.objects.filter(pk=cr.returned_part_id).update(part_status=S.ON_HOLD)
        with self.assertRaisesRegex(ValueError, "on hold"):
            return_unrepaired(cr, user=self.user_a)


class CustomerReturnApiTests(_ReturnFixture):

    def test_receiving_is_gated_and_answers_the_return(self):
        from django.contrib.auth import get_user_model
        op = get_user_model().objects.create_user(username="rma-op", email="op@rma.test",
                                                  password="x", tenant=self.tenant_a)
        self.grant_tenant_permissions(op, self.tenant_a, ["view_parts", "view_customerreturn",
                                                          "full_tenant_access"])
        body = {"part": str(self.shipped.id), "process": str(self.rma_process.id),
                "complaint": "Leaks", "customer_reference": "MF-1"}
        self.authenticate_as(op, self.tenant_a)
        r = self.client.post("/api/CustomerReturns/receive/", body, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            "view_parts", "view_customerreturn", "add_customerreturn", "add_ncr",
            "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.post("/api/CustomerReturns/receive/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["original_erp_id"], "INJ-SN-77")
        self.assertIs(r.json()["is_open"], True)
        r = self.client.get("/api/CustomerReturns/", {"original_part": str(self.shipped.id)})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["count"], 1)

    def test_the_shipment_row_and_part_page_lead_to_receiving_it(self):
        # Walk 2026-11-30: the dock reaches a shipped unit from its shipment, and its
        # part page names the shipment it left on.
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            "view_parts", "view_customershipment", "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)
        row = lambda: self.client.get(f"/api/CustomerShipments/{self.shipment.id}/").json()["parts"][0]
        self.assertEqual((row()["part_type"], row()["part_status"], row()["has_return"]),
                         (str(self.pt.id), "SHIPPED", False))
        part = self.client.get(f"/api/Parts/{self.shipped.id}/").json()
        self.assertEqual((part["customer_shipment"], part["customer_shipment_number"]),
                         (str(self.shipment.id), self.shipment.shipment_number))
        self._receive()
        self.assertIs(row()["has_return"], True)


class ShipmentVoidPermTests(_ReturnFixture):
    """Voiding a shipment is Shipping's, Production Manager's, QA Manager's and Tenant
    Admin's — not every staff role's (user ruling 2026-11-30)."""

    def test_only_the_named_roles_hold_it(self):
        from Tracker.presets import GROUP_PRESETS
        holders = {p['name'] for p in GROUP_PRESETS.values()
                   if p['permissions'] != '__all__' and 'void_customershipment' in p['permissions']}
        self.assertEqual(holders, {"Shipping", "Production Manager", "QA Manager", "Tenant Admin"})

    def test_receiving_and_an_operator_are_refused_and_shipping_voids(self):
        from Tracker.presets import GROUP_PRESETS
        url = f"/api/CustomerShipments/{self.shipment.id}/void/"
        for i, role in enumerate(("Receiving", "Operator", "Shipping")):
            user = get_user_model().objects.create_user(
                username=f"void-{i}", email=f"void{i}@rma.test", password="x", tenant=self.tenant_a)
            perms = next(p['permissions'] for p in GROUP_PRESETS.values() if p['name'] == role)
            self.grant_tenant_permissions(user, self.tenant_a, list(perms))
            self.authenticate_as(user, self.tenant_a)
            r = self.client.post(url, {"reason": "wrong truck"}, format="json")
            self.assertEqual(r.status_code, 200 if role == "Shipping" else 403, (role, r.content))
        self.shipment.refresh_from_db()
        self.assertTrue(self.shipment.is_voided)


class ShipStockUnitTests(_ReturnFixture):
    """User go 2026-11-30: a build-to-stock unit (no order) ships from Ship stock to the
    customer chosen there; a unit that is someone else's is refused."""

    def test_a_stock_unit_ships_to_the_customer_named(self):
        from Tracker.services.mes.shipping import ship
        spare = Parts.objects.create(tenant=self.tenant_a, ERP_id="SPARE-1", part_type=self.pt,
                                     part_status=S.IN_STOCK)
        shipment = ship(tenant=self.tenant_a, user=self.user_a, parts=[spare], customer=self.customer)
        spare.refresh_from_db()
        self.assertEqual((spare.part_status, spare.customer_shipment_id), (S.SHIPPED, shipment.id))
        other = Companies.objects.create(tenant=self.tenant_a, name="Other Co", is_customer=True)
        theirs = Parts.objects.create(tenant=self.tenant_a, ERP_id="SPARE-2", part_type=self.pt,
                                      part_status=S.IN_STOCK, order=self.order)
        with self.assertRaisesRegex(ValueError, "another customer"):
            ship(tenant=self.tenant_a, user=self.user_a, parts=[theirs], customer=other)
