"""Reports hunt 2a, round 2 — 2026-12-10 (batch 30). Each test failed on the code before
its fix.

S1: the gauges calibration planning covers are one rule (current, not deleted, calibrated
by the gauge's own rule, not retired), read by both report adapters and the dashboard.
S2: a reading whose substep completion was voided is taken back — it leaves SPC (and the
traveler) until re-captured. S3: the RTV sheet prints the supplier's address.
"""
from datetime import datetime, timedelta
from decimal import Decimal

from django.utils import timezone

from Tracker.models import (
    CalibrationRecord, Companies, EquipmentType, Equipments, MaterialLot,
)
from Tracker.services.core.clock import tenant_today
from Tracker.tests.base import TenantTestCase


# --- S1: one calibration-planning rule ---------------------------------------------------

class CalibrationPlanningTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ['view_calibrationrecord', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self.gauges = EquipmentType.objects.create(tenant=self.tenant_a, name="Micrometer",
                                                   requires_calibration=True)
        today = tenant_today(self.tenant_a)
        # Each gauge overdue (due five days ago) and due soon is never in play: one bucket.
        for name, kw in (("MIC-PLANNED", {}),
                         ("MIC-EXEMPT", {"_requires_calibration_override": False}),
                         ("MIC-RETIRED", {"status": "RETIRED"}),
                         ("MIC-DOWN", {"status": "OUT_OF_SERVICE"})):
            eq = Equipments.objects.create(tenant=self.tenant_a, name=name,
                                           equipment_type=self.gauges, **kw)
            CalibrationRecord.objects.create(tenant=self.tenant_a, equipment=eq, result="PASS",
                                             calibration_date=today - timedelta(days=100),
                                             due_date=today - timedelta(days=5))
        self.expected = ["MIC-DOWN", "MIC-PLANNED"]   # out of service still needs calibrating

    def test_the_calibration_due_report(self):
        from Tracker.reports.adapters.calibration_due import CalibrationDueAdapter
        ctx = CalibrationDueAdapter().build_context({}, self.user_a, self.tenant_a)
        self.assertEqual((sorted(i.equipment_name for i in ctx.items), ctx.overdue_count),
                         (self.expected, 2))

    def test_the_checking_aids_report(self):
        from Tracker.reports.adapters.checking_aids import CheckingAidsAdapter
        items = CheckingAidsAdapter().build_context({}, self.user_a, self.tenant_a).items
        self.assertEqual(sorted(i.name for i in items), self.expected)

    def test_the_dashboard(self):
        stats = self.client.get("/api/CalibrationRecords/stats/").json()
        self.assertEqual((stats["total_equipment"], stats["overdue"]), (2, 2))
        body = self.client.get("/api/CalibrationRecords/overdue/").json()
        rows = body["results"] if isinstance(body, dict) else body
        self.assertEqual(len(rows), 2)

    def test_due_soon(self):
        today = tenant_today(self.tenant_a)
        CalibrationRecord.objects.filter(tenant=self.tenant_a).update(due_date=today + timedelta(days=5))
        body = self.client.get("/api/CalibrationRecords/due-soon/").json()
        rows = body["results"] if isinstance(body, dict) else body
        self.assertEqual(len(rows), 2)


# --- S2: a voided routine reading is taken back -------------------------------------------

class VoidedReadingTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.models import MeasurementDefinition, PartTypes, StepExecution, SubstepCompletion
        from Tracker.tests.test_advancement_engine import _build_lot, _complete_substeps_for_part
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Shaft")
        lot = _build_lot(tenant=self.tenant_a, user=self.user_a, part_type=pt, num_steps=1,
                         num_parts=1, substeps_per_step=1, wo_erp_id="WO-SPC")
        part = lot["parts"][0]
        [self.substep] = lot["substeps_by_step"][0]
        _complete_substeps_for_part(tenant=self.tenant_a, user=self.user_a, part=part,
                                    substeps=[self.substep])
        self.visit = StepExecution.get_current_execution(part)
        self.defn = MeasurementDefinition.objects.create(
            tenant=self.tenant_a, step=lot["steps"][0], label="OD", type="NUMERIC",
            nominal=10.0, upper_tol=0.05, lower_tol=0.05)
        from Tracker.models import StepExecutionMeasurement
        self.reading = StepExecutionMeasurement.objects.create(
            tenant=self.tenant_a, step_execution=self.visit, substep=self.substep,
            measurement_definition=self.defn, value=Decimal("10.20"), recorded_by=self.user_a)
        SubstepCompletion.objects.filter(step_execution=self.visit, substep=self.substep
                                         ).update(is_voided=True)

    def test_spc_leaves_a_voided_reading_out(self):
        from Tracker.services.qms.spc_ingest import collect_spc_rows
        now = timezone.now()
        rows = collect_spc_rows(tenant=self.tenant_a, measurement_id=self.defn.id,
                                start=now - timedelta(days=1), end=now + timedelta(days=1))
        self.assertEqual(rows, [])

    def test_a_voided_out_of_spec_reading_doesnt_hold_but_its_reopened_substep_does(self):
        from Tracker.services.mes.gates import GateCode, release_blockers
        from Tracker.services.mes.step_gates import set_gates_from_flags
        step = self.visit.step
        set_gates_from_flags(step, block_on_measurement_failure=True)
        step.refresh_from_db()
        codes = {b.code for b in release_blockers(step, self.visit, self.visit.part.work_order)}
        self.assertNotIn(GateCode.MEASUREMENT_OUT_OF_SPEC, codes)
        self.assertIn(GateCode.SUBSTEPS_INCOMPLETE, codes)   # not until it's re-captured

    def test_the_first_piece_buy_off_doesnt_attest_a_voided_reading(self):
        from unittest import mock
        from Tracker.services.qms.fpi import first_piece_readings
        with mock.patch("Tracker.services.qms.fpi._piece_visits", return_value=[self.visit]):
            self.assertEqual(first_piece_readings(object()), [])

    def test_the_traveler_leaves_a_voided_reading_out(self):
        from Tracker.reports.adapters.work_order_traveler import WorkOrderTravelerAdapter
        ctx = WorkOrderTravelerAdapter().build_context(
            {"id": self.visit.part.work_order_id, "part": self.visit.part_id}, self.user_a, self.tenant_a)
        [row] = [o for o in ctx.operations if o.step_name == self.visit.step.name]
        self.assertEqual([r for r in row.recorded if "OD" in r], [])   # the voided reading

    def test_the_counting_rule_keeps_a_recaptured_reading(self):
        from Tracker.models import StepExecutionMeasurement, SubstepCompletion
        # Re-captured as the capture does it: the voided completion retired (deleted_at),
        # a live one in its place (operator_capture).
        SubstepCompletion.objects.filter(step_execution=self.visit, substep=self.substep
                                         ).update(deleted_at=timezone.now())
        SubstepCompletion.objects.create(tenant=self.tenant_a, step_execution=self.visit,
                                         substep=self.substep, completed_by=self.user_a)
        self.assertEqual(list(StepExecutionMeasurement.objects.counting()
                              .values_list("pk", flat=True)), [self.reading.pk])


# --- S3: the RTV sheet's supplier address --------------------------------------------------

class RtvAddressTests(TenantTestCase):

    def test_the_supplier_address_prints(self):
        from Tracker.reports.adapters.rtv_sheet import build_rtv_sheet_context
        acme = Companies.objects.create(tenant=self.tenant_a, name="Acme",
                                        address="1 Dock Rd\nSpringfield")
        lot = MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number="L-RTVA", material_description="Seal",
            quantity=Decimal(5), quantity_remaining=Decimal(5), unit_of_measure="EA",
            supplier=acme, status="REJECTED")
        ctx = build_rtv_sheet_context(lot, self.tenant_a, self.user_a)
        self.assertEqual(ctx.supplier_address, "1 Dock Rd\nSpringfield")

    def test_the_template_prints_it(self):
        import json
        from pathlib import Path
        from Tracker.reports.services.typst_generator import generate_typst_pdf
        fixtures = Path(__file__).resolve().parent.parent / "reports" / "tests" / "fixtures"
        data = json.loads((fixtures / "rtv_sheet_sample.json").read_text(encoding="utf-8"))
        data["supplier_address"] = "1 Dock Rd\nSpringfield"
        self.assertTrue(generate_typst_pdf("rtv_sheet.typ", data).startswith(b"%PDF"))
