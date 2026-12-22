"""Pattern search pilot — 2026-12-17 (batch 57). Each test failed on the code before its
change (batch 56's, ba666366). Three service homes carry the fixes: what a part's
status implies (part_status.after_status_change), how a work order ends
(work_order.end_work_order), and how a record goes back to work (parts.put_back_to_work).
"""
import datetime
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.utils import timezone

from Tracker.models import (
    NCR, Parts, PartsStatus, StepExecution, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase, make_disposition
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep


# --- 1: a release back to stock completes its order ----------------------------------------------

class ReleaseCascadeTests(_AtAStep):

    def test_released_back_to_stock_the_order_completes(self):
        from Tracker.services.qms.disposition import decide_disposition
        Parts.objects.filter(work_order=self.wo).delete()   # tenant-safe: fixture, one unit
        part = self._part("P-57-1", PartsStatus.QUARANTINED)
        Parts.objects.filter(pk=part.pk).update(status_before_quarantine=PartsStatus.IN_STOCK)  # tenant-safe: fixture
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "ENG-57"})
        part.refresh_from_db()
        self.wo.refresh_from_db()
        self.assertEqual((part.part_status, self.wo.workorder_status),
                         (PartsStatus.IN_STOCK, WorkOrderStatus.COMPLETED))


# --- 2: a reopened core is back in the queue -----------------------------------------------------

class ReopenedCoreVisitTests(TenantTestCase):

    def test_a_reopened_core_has_a_visit_at_its_step(self):
        from Tracker.models import PartTypes, Steps
        from Tracker.services.reman.core import reopen_core, scrap_core
        from Tracker.services.reman.core_part import create_core
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Injector Core", ID_prefix="INJ")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Teardown")
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-57-2", quantity=1,
                                      workorder_status="IN_PROGRESS")
        core = create_core(tenant=self.tenant_a, core_number="CORE-57", core_type=pt,
                           received_date=date.today(), received_by=self.user_a, condition_grade="B",
                           status="RECEIVED", work_order=wo, step=step)
        core.status = "IN_DISASSEMBLY"
        core.save()
        scrap_core(core, reason="Thought it cracked", category="DAMAGED_AT_TEARDOWN")
        core.refresh_from_db()
        reopen_core(core, self.user_a, "A casting mark, not a crack")
        core.part.refresh_from_db()
        self.assertIsNotNone(StepExecution.get_current_execution(core.part))


# --- 3: an ended order keeps no open hold ---------------------------------------------------------

class EndedOrderHoldTests(_AtAStep):

    def test_cancelling_a_held_order_clears_its_hold(self):
        from Tracker.models import WorkOrderHold
        from Tracker.services.mes.work_order import cancel_work_order
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status=WorkOrderStatus.ON_HOLD)  # tenant-safe: fixture
        hold = WorkOrderHold.objects.create(tenant=self.tenant_a, work_order=self.wo,
                                            reason="CUSTOMER", placed_by=self.user_a)
        self.wo.refresh_from_db()
        cancel_work_order(self.wo, user=self.user_a)
        hold.refresh_from_db()
        self.assertIsNotNone(hold.cleared_at)
        self.assertIn("ended", hold.clear_notes)


# --- 4: deleting the latest calibration re-applies the one that stands ---------------------------

class CalibrationArchiveTests(TenantTestCase):

    def test_archiving_a_failed_latest_puts_the_gauge_back_in_service(self):
        from Tracker.models import CalibrationRecord, Equipments, EquipmentType
        eq_type = EquipmentType.objects.create(tenant=self.tenant_a, name="Micrometer")
        gauge = Equipments.objects.create(tenant=self.tenant_a, name="MIC-1", serial_number="MIC-1",
                                          equipment_type=eq_type)
        today = date.today()
        CalibrationRecord.objects.create(tenant=self.tenant_a, equipment=gauge, result="PASS",
                                         calibration_date=today - timedelta(days=30),
                                         due_date=today + timedelta(days=150))
        failed = CalibrationRecord.objects.create(tenant=self.tenant_a, equipment=gauge, result="FAIL",
                                                  calibration_date=today,
                                                  due_date=today + timedelta(days=180))
        gauge.refresh_from_db()
        self.assertEqual(gauge.status, "OUT_OF_SERVICE")
        failed.archived = True   # entered against the wrong gauge
        failed.save()
        gauge.refresh_from_db()
        self.assertEqual(gauge.status, "IN_SERVICE")


# --- 5: the return-unrepaired button reads the service's rule -----------------------------------

class ReturnUnrepairedRuleTests(_AtAStep):

    def test_a_return_with_its_decision_closed_under_its_ncr_can_still_go_back(self):
        from Tracker.serializers.customer_return import CustomerReturnSerializer
        part = self._part("P-57-5", PartsStatus.QUARANTINED)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step,
                             disposition_type="RETURN_TO_CUSTOMER", current_state="CLOSED",
                             decision_authorized_by=self.user_a)
        ret = SimpleNamespace(status="OPEN", returned_part_id=part.pk, ncr_id=d.ncr_id)
        self.assertTrue(CustomerReturnSerializer().get_can_return_unrepaired(ret))


# --- 6: a shipped unit isn't "at" its step on the tracker ----------------------------------------

class ProcessStagesTests(_AtAStep):

    def test_a_shipped_unit_counts_as_through_the_route(self):
        from Tracker.models import Companies, Orders
        order = Orders.objects.create(tenant=self.tenant_a, name="O-57",
                                      company=Companies.objects.create(tenant=self.tenant_a, name="C57"))
        WorkOrder.objects.filter(pk=self.wo.pk).update(related_order=order)  # tenant-safe: fixture
        Parts.objects.create(tenant=self.tenant_a, ERP_id="P-57-6", part_type=self.pt, work_order=self.wo,
                             order=order, step=self.step, part_status=PartsStatus.SHIPPED)
        [stage] = order.get_process_stages()
        self.assertFalse(stage["is_current"])   # shipped: not "at" the step any more


# --- 7: a unit scrapped at the vendor isn't brought back alive -----------------------------------

class OutsideReturnGuardTests(TenantTestCase):

    def test_receiving_back_leaves_a_scrapped_unit_scrapped(self):
        from Tracker.services.mes import outside_process as osp
        from Tracker.tests.test_outside_process import _OSPFixtureMixin
        fx = type("F", (_OSPFixtureMixin,), {})()
        fx.tenant_a = self.tenant_a
        fx._build_fixtures(n_parts=2)
        shipment = osp.send_parts_out(step=fx.osp_step, parts=fx.parts, user=self.user_a)
        Parts.objects.filter(pk=fx.parts[0].pk).update(part_status=PartsStatus.SCRAPPED)  # tenant-safe: scrapped while away
        osp.receive_parts_back(shipment, self.user_a)
        statuses = {p.ERP_id: p.part_status for p in Parts.objects.filter(pk__in=[p.pk for p in fx.parts])}
        self.assertEqual(statuses, {fx.parts[0].ERP_id: PartsStatus.SCRAPPED,
                                    fx.parts[1].ERP_id: PartsStatus.AWAITING_QA})


# --- 8: voiding a stock unit's shipment doesn't reopen its order ---------------------------------

class VoidShipmentTests(_AtAStep):

    def test_voiding_a_stock_units_shipment_leaves_its_order_complete(self):
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import Companies, CustomerShipment, RecordEdit
        from Tracker.services.mes.shipping import void_shipment
        customer = Companies.objects.create(tenant=self.tenant_a, name="Fleet 57", is_customer=True)
        shipment = CustomerShipment.objects.create(tenant=self.tenant_a, customer=customer)
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id="P-57-8", part_type=self.pt,
                                    work_order=self.wo, step=self.step, part_status=PartsStatus.SHIPPED,
                                    customer_shipment=shipment)
        RecordEdit.objects.create(tenant=self.tenant_a, content_type=ContentType.objects.get_for_model(Parts),
                                  object_id=part.id, field_name="part_status", old_value=PartsStatus.IN_STOCK,
                                  new_value=PartsStatus.SHIPPED, reason=f"Shipped on {shipment.shipment_number}",
                                  edited_by=self.user_a)
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status=WorkOrderStatus.COMPLETED)  # tenant-safe: fixture
        void_shipment(shipment, user=self.user_a, reason="Wrong unit picked")
        self.wo.refresh_from_db()
        part.refresh_from_db()
        self.assertEqual((part.part_status, self.wo.workorder_status),
                         (PartsStatus.IN_STOCK, WorkOrderStatus.COMPLETED))


# --- 9: the plausibles -------------------------------------------------------------------------

class PlausibleTests(_AtAStep):

    def _lot(self, n, status="AWAITING_INSPECTION"):
        from Tracker.models import MaterialLot
        return MaterialLot.objects.create(tenant=self.tenant_a, lot_number=n, quantity=Decimal(10),
                                          quantity_remaining=Decimal(10), unit_of_measure="EA",
                                          status=status, received_date=date.today())

    def test_an_unconfirmed_whole_lot_request_isnt_a_decision(self):
        from Tracker.services.qms.ncr import anything_decided
        d = make_disposition(tenant=self.tenant_a, material_lot=self._lot("L-57-9"),
                             disposition_type="RETURN_TO_SUPPLIER", decided=False)
        self.assertFalse(anything_decided(d.ncr))

    def test_a_deleted_failing_report_doesnt_hold_its_ncr_open(self):
        from Tracker.models import QualityReports
        from Tracker.services.qms.ncr import sync_state
        part = self._part("P-57-9R", PartsStatus.IN_PROGRESS)
        ncr = NCR.objects.create(tenant=self.tenant_a, step=self.step)
        # A FAIL recorded then deleted — written without the save signal, which would open
        # a decision and keep the NCR open for its own reason.
        deleted = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                                status="PASS", ncr=ncr)
        QualityReports.objects.filter(pk=deleted.pk).update(status="FAIL", archived=True)  # tenant-safe: fixture
        QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step, status="PASS",
                                      ncr=ncr)
        self.assertFalse(ncr.dispositions.exists())
        sync_state(ncr.pk)
        ncr.refresh_from_db()
        self.assertEqual(ncr.state, "CLOSED")

    def test_an_override_pending_on_an_ended_visit_expires(self):
        from Tracker.models.qms import BlockType, OverrideStatus, StepOverride
        from Tracker.services.mes.parts import end_open_executions
        part = self._part("P-57-9O", PartsStatus.IN_PROGRESS)
        ex = StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                          visit_number=1, status="IN_PROGRESS")
        o = StepOverride.objects.create(tenant=self.tenant_a, step_execution=ex,
                                        block_type=BlockType.ROLLBACK, requested_by=self.user_a,
                                        reason="late rollback", status=OverrideStatus.PENDING,
                                        expires_at=timezone.now() + timedelta(hours=4))
        end_open_executions(part)
        o.refresh_from_db()
        self.assertEqual(o.status, OverrideStatus.EXPIRED)

    def test_a_lot_in_receiving_isnt_split_whole(self):
        from Tracker.services.mes.material_lot import split_material_lot
        with self.assertRaisesMessage(ValueError, "rather than splitting all of it off"):
            split_material_lot(self._lot("L-57-9S"), Decimal(10))

    def test_the_import_template_offers_what_the_import_takes(self):
        # The live Parts template: the model's columns, with the importer's choices.
        from Tracker.serializers.csv_import import PartsCSVImportSerializer
        from Tracker.services.mes.part_status import IMPORTABLE_STATUSES
        wanted = PartsCSVImportSerializer.Meta.import_column_choices['part_status']
        self.assertEqual(set(wanted()), set(IMPORTABLE_STATUSES))

    def test_the_order_book_counts_installed_units_as_done(self):
        from Tracker.services.mes.order_book import DONE_STATUSES, IN_WORK_STATUSES
        self.assertIn(PartsStatus.INSTALLED, DONE_STATUSES)
        self.assertIn(PartsStatus.CORE_BANKED, DONE_STATUSES)
        self.assertNotIn(PartsStatus.SHIPPED, DONE_STATUSES)
        self.assertNotIn(PartsStatus.PENDING, IN_WORK_STATUSES)

    def test_an_unconfirmed_request_isnt_a_supplier_reject(self):
        from Tracker.models import Companies, MaterialLot
        from Tracker.services.qms.supplier_scorecard import compute_supplier_scorecard
        supplier = Companies.objects.create(tenant=self.tenant_a, name="Vendor 57")
        lot = self._lot("L-57-9V", status="QUARANTINE")
        MaterialLot.objects.filter(pk=lot.pk).update(supplier=supplier)  # tenant-safe: fixture
        make_disposition(tenant=self.tenant_a, material_lot=lot, disposition_type="RETURN_TO_SUPPLIER",
                         decided=False)
        self.assertEqual(compute_supplier_scorecard(supplier).lots_rejected, 0)


# --- 10: a held order is still demand and supply in sourcing (user ruling 2026-12-17) -----------

class HeldOrderSourcingTests(_AtAStep):

    def test_a_held_orders_material_is_demand_and_says_held(self):
        from Tracker.models import BOM, BOMLine, Material, WorkOrderHold
        from Tracker.services.mes.requirements import sourcing_requirements
        bar = Material.objects.create(tenant=self.tenant_a, name="Bar 57", part_number="BAR-57")
        bom = BOM.objects.create(tenant=self.tenant_a, part_type=self.pt, bom_type="ASSEMBLY",
                                 status="RELEASED", revision="A")
        BOMLine.objects.create(tenant=self.tenant_a, bom=bom, line_number=1, source="BUY",
                               material=bar, quantity=Decimal(2))
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status=WorkOrderStatus.ON_HOLD)  # tenant-safe: fixture
        WorkOrderHold.objects.create(tenant=self.tenant_a, work_order=self.wo, reason="CUSTOMER",
                                     notes="Customer revising the drawing", placed_by=self.user_a)
        [row] = [r for r in sourcing_requirements(self.tenant_a)["source"] if r["material"] == "Bar 57"]
        self.assertEqual(row["qty_short"], 6)   # 3 units x 2
        self.assertTrue(row["held"])
        self.assertEqual(row["held_from"][0]["hold_reason"], "Customer revising the drawing")
