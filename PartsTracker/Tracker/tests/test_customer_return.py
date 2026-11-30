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
        from Tracker.services.qms.disposition import decide_disposition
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
        cr = self._receive(customer_reference="MF-RMA-302")
        with self.assertRaisesRegex(ValueError, "QA decides it first"):
            return_unrepaired(cr, user=self.user_a)
        self._decide(cr, "RETURN_TO_CUSTOMER")
        shipment = return_unrepaired(cr, user=self.user_a, carrier="UPS")
        back = Parts.objects.get(pk=cr.returned_part_id)
        self.assertEqual((back.part_status, back.customer_shipment_id), (S.RMA_CLOSED, shipment.id))
        self.assertEqual(shipment.customer, self.customer)
        cr.refresh_from_db()
        self.assertEqual(outcome(cr), "RETURNED_UNREPAIRED")
        self.assertEqual(delivery_performance(self.tenant_a)["deliveries"], 0)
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
        Parts.objects.filter(pk=cr.returned_part_id).update(part_status=S.IN_STOCK)
        QuarantineDisposition.objects.filter(part=cr.returned_part).update(current_state="CLOSED")
        shipment = ship(tenant=self.tenant_a, user=self.user_a,
                        parts=[Parts.objects.get(pk=cr.returned_part_id)])
        self.assertEqual(shipment.customer, self.customer)
        cr.refresh_from_db()
        self.assertEqual(outcome(cr), "SHIPPED_AGAIN")
        self.assertEqual(delivery_performance(self.tenant_a)["deliveries"], 0)
        self.assertEqual(order_shipping(self.order), before)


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
