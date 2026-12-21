"""QA passed here by the visit's verdict; a lot's SCAR found through its family; the
supplier scorecard counts receiving outcomes; the gauge nag reads the dashboard's rule;
a stored report survives a failed email."""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import (
    Companies, MaterialLot, Parts, PartsStatus, PartTypes, QualityReports, StepExecution, Steps,
)
from Tracker.tests.base import TenantTestCase, make_disposition


def _lot(tenant, n, *, supplier=None, status="ACCEPTED", **extra):
    return MaterialLot.objects.create(
        tenant=tenant, lot_number=n, quantity=Decimal(10), quantity_remaining=Decimal(10),
        unit_of_measure="EA", status=status, received_date=date.today(), supplier=supplier, **extra)


# --- QA passed here: the worst of the visit's reports -------------------------------------

class QaPassedHereTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Nozzle")
        self.step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Inspect")
        self.part = Parts.objects.create(tenant=self.tenant_a, ERP_id="QA-1", part_type=pt,
                                         step=self.step, part_status=PartsStatus.IN_PROGRESS,
                                         requires_sampling=True)
        self.visit = StepExecution.objects.create(tenant=self.tenant_a, part=self.part,
                                                  step=self.step, entered_at=timezone.now())

    def _report(self, status):
        QualityReports.objects.create(tenant=self.tenant_a, part=self.part, step=self.step,
                                      step_execution=self.visit, status=status, explicit_status=status)

    def _both(self):
        from Tracker.services.qms.qa_status import needing_qa, part_passed_qa_here, with_qa_passed
        qs = Parts.objects.filter(pk=self.part.pk)
        one, many = part_passed_qa_here(self.part), with_qa_passed(qs).get()._qa_passed
        self.assertEqual(one, many)
        self.assertEqual(needing_qa(qs).exists(), not one)
        return one

    def test_a_pass_beside_a_fail_hasnt_passed(self):
        self._report("PASS")
        self.assertTrue(self._both())
        self._report("FAIL")
        self.assertFalse(self._both())

    def test_a_pass_beside_a_pending_placeholder_waits(self):
        self._report("PASS")
        self._report("PENDING")
        self.assertFalse(self._both())

    def test_repair_completes_it(self):
        self._report("PENDING")
        self._report("REPAIR")
        self.assertTrue(self._both())


# --- A lot's SCAR: the lot, the delivery it was split from, or its disposition -----------

class LotScarTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.vendor = Companies.objects.create(tenant=self.tenant_a, name="Seal Co")

    def test_a_split_off_lot_finds_its_parents_scar(self):
        from Tracker.services.qms.scar import open_scar_for_lot, open_scar_on_lot
        parent = _lot(self.tenant_a, "SC-1", supplier=self.vendor, status="AWAITING_INSPECTION")
        QualityReports.objects.create(tenant=self.tenant_a, material_lot=parent, status="FAIL")
        child = _lot(self.tenant_a, "SC-1-A", supplier=self.vendor, status="REJECTED", parent_lot=parent)
        scar = open_scar_for_lot(parent)
        self.assertEqual(open_scar_on_lot(child), scar)
        self.assertEqual(open_scar_for_lot(child), scar)

    def test_a_lot_with_no_report_is_found_through_its_disposition(self):
        from Tracker.services.qms.scar import open_scar_for_lot
        lot = _lot(self.tenant_a, "SC-2", supplier=self.vendor, status="REJECTED")
        d = make_disposition(tenant=self.tenant_a, material_lot=lot, disposition_type="SCRAP")
        first = open_scar_for_lot(lot, user=self.user_a)
        self.assertEqual(open_scar_for_lot(lot, user=self.user_a), first)
        d.ncr.refresh_from_db()
        self.assertEqual(d.ncr.capa_decision, "PROMOTED")

    def test_a_deleted_scar_isnt_the_lots(self):
        from Tracker.models import CAPA
        from Tracker.services.qms.scar import open_scar_for_lot, open_scar_on_lot
        lot = _lot(self.tenant_a, "SC-3", supplier=self.vendor, status="AWAITING_INSPECTION")
        QualityReports.objects.create(tenant=self.tenant_a, material_lot=lot, status="FAIL")
        scar = open_scar_for_lot(lot)
        CAPA.objects.filter(pk=scar.pk).update(archived=True)
        self.assertIsNone(open_scar_on_lot(lot))


# --- The scorecard counts the receiving outcome ------------------------------------------

class ScorecardOutcomeTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.vendor = Companies.objects.create(tenant=self.tenant_a, name="Bolt Co")

    def _card(self):
        from Tracker.services.qms.supplier_scorecard import compute_supplier_scorecard
        return compute_supplier_scorecard(self.vendor)

    def test_accepted_stock_held_later_is_still_accepted(self):
        _lot(self.tenant_a, "B-1", supplier=self.vendor, status="QUARANTINE", held_from="ACCEPTED",
             hold_reason="SHELF_LIFE_EXPIRED")
        card = self._card()
        self.assertEqual((card.lots_accepted, card.lots_rejected), (1, 0))

    def test_a_reject_after_acceptance_counts_only_when_supplier_caused(self):
        from Tracker.services.qms.lot_reject import reject_remainder
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["reject_whole_lot"])
        lot = _lot(self.tenant_a, "B-2", supplier=self.vendor)
        with self.assertRaisesMessage(ValueError, "Say whether Bolt Co caused this"):
            reject_remainder(lot, self.user_a, disposition_type="SCRAP", description="Dropped")
        reject_remainder(lot, self.user_a, disposition_type="SCRAP", description="Dropped",
                         supplier_caused=False)
        card = self._card()
        self.assertEqual((card.lots_accepted, card.lots_rejected), (1, 0))
        other = _lot(self.tenant_a, "B-3", supplier=self.vendor)
        reject_remainder(other, self.user_a, disposition_type="RETURN_TO_SUPPLIER",
                         description="Cracks found in use", supplier_caused=True)
        card = self._card()
        self.assertEqual((card.lots_accepted, card.lots_rejected), (1, 1))

    def test_the_reject_remainder_api_asks_and_records_it(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            "reject_whole_lot", "view_materiallot", "change_materiallot", "add_materiallot",
            "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)
        lot = _lot(self.tenant_a, "B-4", supplier=self.vendor)
        url = f"/api/MaterialLots/{lot.id}/reject-remainder/"
        r = self.client.post(url, {"disposition_type": "SCRAP", "description": "Wet"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        r = self.client.post(url, {"disposition_type": "SCRAP", "description": "Wet",
                                   "supplier_caused": False}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIs(lot.dispositions.get().supplier_caused, False)

    def test_returned_cores_arent_supply(self):
        _lot(self.tenant_a, "B-5", supplier=self.vendor, holds_cores=True)
        self.assertEqual(self._card().lots_received, 0)
        self.authenticate_superuser(tenant=self.tenant_a)
        body = self.client.get("/api/Companies/", {"supplying": "true"}).json()
        rows = body.get("results", body) if isinstance(body, dict) else body
        self.assertNotIn(str(self.vendor.id), [str(r["id"]) for r in rows])

    def test_the_standings_review_reaches_a_supplier_whose_lots_moved_on(self):
        from Tracker.tasks import review_supplier_standings
        _lot(self.tenant_a, "B-6", supplier=self.vendor, status="CONSUMED")
        with mock.patch("Tracker.services.qms.supplier_standing.review_and_notify") as review:
            review.return_value = mock.Mock(recommended_action="NONE")
            review_supplier_standings()
        self.assertIn(self.vendor.pk, [c.args[0].pk for c in review.call_args_list])

    def test_conditional_only_gets_no_suspension_recommendation(self):
        """User ruling 2026-12-21: a supplier whose active qualifications are all
        CONDITIONAL gets no suspension-review recommendation, whatever its scorecard."""
        from Tracker.services.qms.supplier_scorecard import SupplierScorecard
        from Tracker.services.qms.supplier_standing import ACTION_NONE, _recommend
        card = SupplierScorecard(
            supplier_id="x", lots_received=10, lots_accepted=5, lots_rejected=5, lots_inspected=10,
            reject_rate=0.5, coc_compliance=1.0, on_time_rate=None, promised_lots=0,
            open_scar_count=2, rating="C", rating_reason="2 open SCAR(s)")
        self.assertEqual(_recommend(card, ["CONDITIONAL"])[0], ACTION_NONE)


# --- The gauge nag: planned gauges, the request's tenant -----------------------------------

class GaugeNagPlannedTests(TenantTestCase):

    def test_a_retired_gauge_isnt_nagged(self):
        from Tracker.models import CalibrationRecord, EquipmentType, Equipments, QualityReportEquipment
        from Tracker.services.qms.gauge_nag import my_gauge_nag
        mics = EquipmentType.objects.create(tenant=self.tenant_a, name="Mic", requires_calibration=True)
        gauge = Equipments.objects.create(tenant=self.tenant_a, name="Mic-1", equipment_type=mics)
        report = QualityReports.objects.create(tenant=self.tenant_a, status="PASS", detected_by=self.user_a)
        QualityReportEquipment.objects.create(quality_report=report, equipment=gauge)
        CalibrationRecord.objects.create(
            tenant=self.tenant_a, equipment=gauge, result="PASS",
            calibration_date=date.today() - timedelta(days=400), due_date=date.today() - timedelta(days=5))
        names = lambda: [r["equipment_name"] for r in my_gauge_nag(self.user_a, tenant=self.tenant_a)]  # noqa: E731
        self.assertEqual(names(), ["Mic-1"])
        Equipments.objects.filter(pk=gauge.pk).update(status="RETIRED")
        self.assertEqual(names(), [])


# --- A report stored but not emailed stays completed ---------------------------------------

class ReportEmailFailureTests(TenantTestCase):

    def test_a_failed_send_leaves_it_completed(self):
        from Tracker.models import GeneratedReport
        from Tracker.reports.tasks import generate_and_email_report
        with mock.patch("Tracker.reports.services.pdf_generator.PdfGenerator.generate",
                        return_value=b"%PDF-1.4 test"), \
                mock.patch("Tracker.reports.services.pdf_generator.PdfGenerator.get_filename",
                           return_value="r.pdf"), \
                mock.patch("Tracker.reports.services.pdf_generator.PdfGenerator.get_title",
                           return_value="Report"), \
                mock.patch("django.core.mail.EmailMessage.send", side_effect=OSError("no SMTP")):
            result = generate_and_email_report.run(
                self.user_a.id, self.user_a.email, "calibration_due", {}, str(self.tenant_a.id))
        report = GeneratedReport.objects.get(pk=result["report_id"])
        self.assertEqual(report.status, GeneratedReport.ReportStatus.COMPLETED, report.error_message)
        self.assertIn("didn't send", report.error_message)
        self.assertIsNotNone(report.document_id)
