"""Reports hunt round 1, round 2 — 2026-12-10 (batch 28). Each test failed on the code
before its fix (the should-stay cases say so)."""
import json
from decimal import Decimal
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.test import SimpleTestCase

from Tracker.models import (
    CAPA, MaterialLot, Parts, PartTypes, Processes, ProcessStep, QualityReports, Steps,
    StepExecution, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase, make_disposition
from Tracker.tests.test_customer_shipping import _Fixture as _ShippingFixture

FIXTURES = Path(__file__).resolve().parent.parent / "reports" / "tests" / "fixtures"


def _lot(tenant, number, **kw):
    kw.setdefault("quantity", Decimal(10))
    kw.setdefault("quantity_remaining", kw["quantity"])
    kw.setdefault("unit_of_measure", "EA")
    return MaterialLot.objects.create(tenant=tenant, lot_number=number,
                                      material_description="Seal kit", **kw)


# --- R1 / R6 / RMA: lots and returns that leave -----------------------------------------

class ShippedAsALotTests(_ShippingFixture):

    def test_r1_a_lot_shipped_whole_is_on_its_trace_pdf(self):
        from Tracker.reports.adapters.lot_trace import build_lot_trace_context
        from Tracker.services.mes.shipping import ship
        lot = _lot(self.tenant, "L-TR", status="ACCEPTED")
        shipment = ship(tenant=self.tenant, user=self.user, customer=self.fleet,
                        lots=[{"lot": lot, "quantity": None}])
        ctx = build_lot_trace_context(lot, self.tenant)
        self.assertEqual([(s.lot_number, s.quantity, s.customer, s.shipment) for s in ctx.shipped],
                         [("L-TR", "10 EA", "Fleet Co", shipment.shipment_number)])

    def test_r6_customer_property_reads_its_condition_not_its_status(self):
        from Tracker.reports.adapters.shipment_documents import build_shipment_document_context
        from Tracker.services.mes.shipping import ship
        lot = _lot(self.tenant, "L-CP", status="ACCEPTED", owner=self.fleet)
        shipment = ship(tenant=self.tenant, user=self.user, customer=self.fleet,
                        lots=[{"lot": lot, "quantity": None}])
        [row] = build_shipment_document_context(shipment, self.tenant, self.user).customer_property
        self.assertEqual(row.condition, "Unused — returned as received")

    def test_a_returned_unit_is_certified_for_the_work_done(self):
        from Tracker.reports.adapters.shipment_documents import build_shipment_document_context
        first = self._part("RMA-1")
        self._ship([first])
        first.refresh_from_db()
        back = self._part("RMA-1-R")
        Parts.objects.filter(pk=back.pk).update(returned_from=first)
        resp = self._ship([back])
        from Tracker.models import CustomerShipment
        ctx = build_shipment_document_context(CustomerShipment.objects.get(pk=resp.json()["id"]),
                                              self.tenant, self.user, certifiable_only=True)
        self.assertEqual(ctx.work_done, "repaired")


# --- R2: a removed component isn't traced into the unit ---------------------------------

class RemovedComponentTests(TenantTestCase):

    def test_r2_a_removed_fitting_isnt_climbed(self):
        from django.utils import timezone
        from Tracker.models import AssemblyUsage
        from Tracker.services.mes.lot_trace import _climb
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
        comp = Parts.objects.create(tenant=self.tenant_a, ERP_id="C-1", part_type=pt)
        unit = Parts.objects.create(tenant=self.tenant_a, ERP_id="U-1", part_type=pt)
        AssemblyUsage.objects.create(tenant=self.tenant_a, assembly=unit, component=comp,
                                     installed_by=self.user_a, removed_at=timezone.now())
        self.assertEqual(_climb(comp), [])


# --- Traveler: R3, R4, R8 -----------------------------------------------------------------

class _Traveler(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="Nozzle")
        self.process = Processes.objects.create(tenant=self.tenant_a, name="Build", part_type=self.pt)
        self.step = Steps.objects.create(tenant=self.tenant_a, part_type=self.pt, name="Turn")
        ProcessStep.objects.create(process=self.process, step=self.step, order=1)
        self.wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-T28", quantity=1,
                                           process=self.process,
                                           workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.part = Parts.objects.create(tenant=self.tenant_a, ERP_id="SN-28", part_type=self.pt,
                                         work_order=self.wo, step=self.step)

    def _ctx(self, part=None):
        from Tracker.reports.adapters.work_order_traveler import WorkOrderTravelerAdapter
        params = {"id": self.wo.id, **({"part": part.id} if part else {})}
        return WorkOrderTravelerAdapter().build_context(params, self.user_a, self.tenant_a)


class DrawingInForceTests(_Traveler):

    def test_r3_the_released_revision_prints_not_a_newer_draft(self):
        from Tracker.models import Documents, DocumentType
        from Tracker.reports.adapters.work_order_traveler import _resolve_drawing
        dwg = DocumentType.objects.create(tenant=self.tenant_a, name="Drawing", code="DWG")
        ct = ContentType.objects.get_for_model(PartTypes)

        def doc(version, status, current):
            d = Documents(tenant=self.tenant_a, file_name="N-100.pdf", document_type=dwg,
                          status=status, version=version, is_current_version=current,
                          content_type=ct, object_id=self.pt.pk)
            d.file.save("n100.pdf", ContentFile(b"%PDF-1.4"), save=False)
            d.save()
        doc(1, "RELEASED", False)
        doc(2, "DRAFT", True)   # revised, not yet released
        self.assertEqual(_resolve_drawing(self.pt)[1], "Rev 1")


class TwoLiveReturnReportsTests(_Traveler):

    def test_r4_two_live_reports_on_one_return_dont_break_the_traveler(self):
        from Tracker.models import Companies, OutsideProcessShipment
        apex = Companies.objects.create(tenant=self.tenant_a, name="Apex", is_supplier=True)
        shipment = OutsideProcessShipment.objects.create(tenant=self.tenant_a, supplier=apex,
                                                         step=self.step, work_order=self.wo)
        StepExecution.objects.create(tenant=self.tenant_a, part=self.part, step=self.step,
                                     visit_number=1, status="COMPLETED",
                                     outside_process_shipment=shipment)
        for status in ("PASS", "FAIL"):
            QualityReports.objects.create(tenant=self.tenant_a, osp_shipment=shipment,
                                          step=self.step, status=status, detected_by=self.user_a)
        row = next(o for o in self._ctx(self.part).operations if o.step_name == "Turn")
        self.assertEqual(row.acc_rej, "REJ")   # the worst verdict


class DeletedCharacteristicTests(_Traveler):

    def test_r8_a_deleted_characteristic_isnt_a_spec(self):
        from Tracker.models import MeasurementDefinition
        MeasurementDefinition.objects.create(tenant=self.tenant_a, step=self.step, label="OD",
                                             type="NUMERIC", nominal=1, upper_tol=0.1, lower_tol=0.1)
        MeasurementDefinition.objects.create(tenant=self.tenant_a, step=self.step, label="Gone",
                                             type="NUMERIC", nominal=1, upper_tol=0.1,
                                             lower_tol=0.1, archived=True)
        row = next(o for o in self._ctx().operations if o.step_name == "Turn")
        self.assertFalse(any("Gone" in s for s in row.specs), row.specs)


# --- NCR: R5, R9 --------------------------------------------------------------------------

class NcrPrintTests(TenantTestCase):

    def _ctx(self, ncr):
        from Tracker.reports.adapters.ncr import NcrAdapter
        return NcrAdapter().build_context({"id": ncr.id}, self.user_a, self.tenant_a)

    def test_r5_a_correction_isnt_printed_as_a_defect_found(self):
        from Tracker.models import QualityErrorsList, QualityReportDefect
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id="P-R5", part_type=pt)
        d = make_disposition(tenant=self.tenant_a, part=part, description="Leak")
        qr = QualityReports.objects.create(tenant=self.tenant_a, part=part, status="FAIL", ncr=d.ncr)
        found = QualityErrorsList.objects.create(tenant=self.tenant_a, error_name="Leak")
        fixed = QualityErrorsList.objects.create(tenant=self.tenant_a, error_name="Burr")
        QualityReportDefect.objects.create(report=qr, error_type=found)
        QualityReportDefect.objects.create(report=qr, error_type=fixed, is_correction=True)
        [ref] = [r for r in self._ctx(d.ncr).quality_reports if r.report_number == qr.report_number]
        self.assertEqual([x.error_name for x in ref.defects], ["Leak"])

    def test_r9_closed_with_nothing_decided_says_so(self):
        from Tracker.models import NCR
        lot = _lot(self.tenant_a, "L-R9")
        d = make_disposition(tenant=self.tenant_a, material_lot=lot, description="Out of spec")
        NCR.unscoped.filter(pk=d.ncr_id).update(state="CLOSED")   # tenant-safe: fixture, by pk
        self.assertTrue(self._ctx(d.ncr).closed_without_decision)


# --- CAPA: R7 and the undecided verification -----------------------------------------------

class CapaPrintTests(TenantTestCase):

    def _capa(self, **kw):
        return CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MAJOR",
                                   problem_statement="x", initiated_by=self.user_a, **kw)

    def test_r7_required_but_not_asked_reads_so(self):
        capa = self._capa()
        CAPA.objects.filter(pk=capa.pk).update(approval_required=True, approval_status="NOT_REQUIRED")
        capa.refresh_from_db()
        self.assertEqual(capa.approval_status_label, "Approval required — not yet requested")

    def test_an_undecided_verification_isnt_inconclusive(self):
        from Tracker.models import CapaVerification
        from Tracker.reports.adapters.capa_report import CapaReportAdapter
        capa = self._capa()
        CapaVerification.objects.create(tenant=self.tenant_a, capa=capa, verification_method="Audit",
                                        verification_criteria="No recurrence")
        ctx = CapaReportAdapter().build_context({"id": capa.id}, self.user_a, self.tenant_a)
        self.assertEqual(ctx.verification.effectiveness_result, "UNDECIDED")


# --- The templates' new branches compile ----------------------------------------------------

class NewBranchesCompileTests(SimpleTestCase):

    def _render(self, template, fixture, **overrides):
        from Tracker.reports.services.typst_generator import generate_typst_pdf
        data = json.loads((FIXTURES / f"{fixture}.json").read_text(encoding="utf-8"))
        data.update(overrides)
        self.assertTrue(generate_typst_pdf(template, data).startswith(b"%PDF"))

    def test_lot_trace_with_shipped_lots(self):
        self._render("lot_trace.typ", "lot_trace_sample", uses=[], shipped=[{
            "lot_number": "L-1", "quantity": "10 EA", "customer": "Fleet", "shipment": "SHP-1",
            "shipped_date": "2026-12-10"}])

    def test_ncr_closed_without_decision(self):
        self._render("ncr_report.typ", "ncr_report_sample", state="CLOSED",
                     closed_without_decision=True, combined_into=None)

    def test_capa_required_not_requested(self):
        data = json.loads((FIXTURES / "capa_report_sample.json").read_text(encoding="utf-8"))
        approval = {**data["approval"], "approval_required": True, "approval_status": "NOT_REQUIRED",
                    "approval_status_label": "Approval required — not yet requested",
                    "self_approved": False, "self_approval_note": ""}
        self._render("capa_report.typ", "capa_report_sample", approval=approval)
