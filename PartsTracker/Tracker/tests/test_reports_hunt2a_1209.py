"""Reports hunt round 2a, 2026-12-09 (batch 25). Each test failed on the code before
its fix (the should-stay cases say so)."""
import datetime
from datetime import timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest import mock

from django.core import mail
from rest_framework import serializers as drf_serializers

from Tracker.models import (
    CAPA, CalibrationRecord, Companies, EquipmentType, Equipments, MaterialLot, Tenant,
)
from Tracker.services.core.clock import tenant_today
from Tracker.tests.base import TenantTestCase, make_disposition


# --- K1–K3: checking aids --------------------------------------------------------------------

class CheckingAidsTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.gauges = EquipmentType.objects.create(tenant=self.tenant_a, name="Micrometer",
                                                   requires_calibration=True)
        self.fixtures = EquipmentType.objects.create(tenant=self.tenant_a, name="Fixture",
                                                     requires_calibration=False)
        self.today = tenant_today(self.tenant_a)

    def _items(self):
        from Tracker.reports.adapters.checking_aids import CheckingAidsAdapter
        return CheckingAidsAdapter().build_context({}, self.user_a, self.tenant_a).items

    def test_an_edited_gauge_is_one_row_and_a_deleted_one_none(self):           # K1
        gauge = Equipments.objects.create(tenant=self.tenant_a, name="MIC-1", equipment_type=self.gauges)
        gauge.create_new_version(name="MIC-1 (relabelled)")
        Equipments.objects.create(tenant=self.tenant_a, name="MIC-GONE", equipment_type=self.gauges,
                                  archived=True)
        self.assertEqual([i.name for i in self._items()], ["MIC-1 (relabelled)"])

    def test_the_latest_calibration_spans_versions_and_skips_deleted(self):     # K2
        gauge = Equipments.objects.create(tenant=self.tenant_a, name="MIC-2", equipment_type=self.gauges)
        CalibrationRecord.objects.create(tenant=self.tenant_a, equipment=gauge, result="PASS",
                                         certificate_number="CERT-OLD-VERSION",
                                         calibration_date=self.today - timedelta(days=10),
                                         due_date=self.today + timedelta(days=355))
        new = gauge.create_new_version(name="MIC-2b")
        CalibrationRecord.objects.create(tenant=self.tenant_a, equipment=new, result="PASS",
                                         certificate_number="CERT-DELETED", archived=True,
                                         calibration_date=self.today - timedelta(days=1),
                                         due_date=self.today + timedelta(days=364))
        [item] = self._items()
        self.assertEqual(item.cal_cert_number, "CERT-OLD-VERSION")

    def test_a_gauge_set_to_need_calibration_is_listed(self):                   # K3
        Equipments.objects.create(tenant=self.tenant_a, name="FIX-CAL", equipment_type=self.fixtures,
                                  _requires_calibration_override=True)
        Equipments.objects.create(tenant=self.tenant_a, name="MIC-EXEMPT", equipment_type=self.gauges,
                                  _requires_calibration_override=False)
        self.assertEqual([i.name for i in self._items()], ["FIX-CAL"])


# --- K4: a deviation on a lot names the lot --------------------------------------------------

class DeviationOnALotTests(TenantTestCase):

    def test_the_lot_is_identified(self):
        from Tracker.reports.adapters.deviation_request import DeviationRequestAdapter
        acme = Companies.objects.create(tenant=self.tenant_a, name="Acme Seals")
        lot = MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number="L-DEV", material_description="Viton seal",
            quantity=Decimal(50), quantity_remaining=Decimal(50), unit_of_measure="EA",
            supplier=acme)
        d = make_disposition(tenant=self.tenant_a, material_lot=lot, disposition_type="USE_AS_IS",
                             quantity=Decimal("12.0000"), description="Flash on the lip")
        ctx = DeviationRequestAdapter().build_context({"id": d.id}, self.user_a, self.tenant_a)
        self.assertEqual((ctx.lot_number, ctx.lot_item, ctx.lot_quantity, ctx.lot_supplier),
                         ("L-DEV", "Viton seal", "12 EA", "Acme Seals"))


# --- K5 + SCAR: one SCAR number; only a supplier CAPA ----------------------------------------

class ScarNumberTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.acme = Companies.objects.create(tenant=self.tenant_a, name="Acme")
        self.lot = MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number="L-RTV", material_description="Seal",
            quantity=Decimal(5), quantity_remaining=Decimal(5), unit_of_measure="EA",
            supplier=self.acme, status="REJECTED")
        from Tracker.models import QualityReports
        self.qr = QualityReports.objects.create(tenant=self.tenant_a, material_lot=self.lot,
                                                status="FAIL")

    def _scar(self, **kw):
        capa = CAPA.objects.create(tenant=self.tenant_a, capa_type="SUPPLIER", severity="MAJOR",
                                   supplier=self.acme, problem_statement="Bad seals",
                                   initiated_by=self.user_a, **kw)
        capa.quality_reports.add(self.qr)
        return capa

    def test_the_rtv_sheet_names_the_scar_as_the_scar_does(self):
        from Tracker.reports.adapters.rtv_sheet import build_rtv_sheet_context
        live = self._scar()
        self._scar(status="CANCELLED")
        ctx = build_rtv_sheet_context(self.lot, self.tenant_a, self.user_a)
        self.assertEqual(ctx.scar_numbers, [live.scar_number])
        self.assertTrue(live.scar_number.startswith("SCAR-"))

    def test_a_scar_of_an_internal_capa_is_refused(self):
        from Tracker.reports.adapters.scar import ScarParamsSerializer
        internal = CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MINOR",
                                       problem_statement="x", initiated_by=self.user_a)
        s = ScarParamsSerializer(data={"id": str(internal.id)}, context={"user": self.user_a})
        self.assertFalse(s.is_valid())
        self.assertIn("supplier", str(s.errors))


# --- K6 / K7: the request's tenant, the report's classification ------------------------------

class SwitchedTenantReportTests(TenantTestCase):
    """A user whose home is A, working in B, asks for a report on a B record."""

    def setUp(self):
        super().setUp()
        self.switch_tenant_context(self.tenant_b)
        self.supplier_b = Companies.objects.create(tenant=self.tenant_b, name="B Supplier")
        self.capa_b = CAPA.objects.create(tenant=self.tenant_b, capa_type="SUPPLIER", severity="MAJOR",
                                          supplier=self.supplier_b, problem_statement="B issue",
                                          initiated_by=self.user_b)
        self.user_a._current_tenant = self.tenant_b

    def test_the_download_builds_in_the_working_tenant(self):
        from Tracker.reports.services.pdf_generator import PdfGenerator
        pdf = PdfGenerator().generate("capa_report", {"id": str(self.capa_b.id)}, self.user_a)
        self.assertTrue(pdf.startswith(b"%PDF"))

    def test_the_emailed_scar_is_built_in_b_and_kept_confidential(self):
        from Tracker.models import Documents
        from Tracker.reports.tasks import generate_and_email_report
        result = generate_and_email_report(   # inline: the task body, bound
            user_id=self.user_a.id, user_email=self.user_a.email, report_type="scar",
            params={"id": str(self.capa_b.id)}, tenant_id=str(self.tenant_b.id))
        self.assertEqual(result.get("status"), "success", result)
        doc = Documents.unscoped.filter(tenant=self.tenant_b).order_by("-created_at").first()
        self.assertEqual(doc.classification, "CONFIDENTIAL")
        self.assertEqual(len(mail.outbox), 1)


# --- K8: a repair code's current name --------------------------------------------------------

class ReturnedAsReceivedCurrentNameTests(TenantTestCase):

    def test_the_current_name_prints(self):
        from Tracker.models import RepairCode
        from Tracker.reports.adapters.returned_as_received import _declined_findings
        # Both versions match the code; the lookup keeps the LAST row it reads. Written
        # after the current one, the superseded name was the one printed.
        RepairCode.objects.create(tenant=self.tenant_a, code="NZL-RECON", name="Recondition nozzle",
                                  trigger="RECONDITION")
        RepairCode.objects.create(tenant=self.tenant_a, code="NZL-RECON", name="Old name",
                                  trigger="RECONDITION", is_current_version=False)
        with mock.patch("Tracker.services.reman.repair_routing.codes_needing_approval",
                        return_value=["NZL-RECON"]), \
                mock.patch("Tracker.services.reman.repair_routing.raised_codes",
                           return_value={"NZL-RECON": ["worn tip"]}):
            self.assertEqual(_declined_findings(object()), ["Recondition nozzle: worn tip"])


# --- O1: SPC reads live reports only ---------------------------------------------------------

class SpcLiveReportsTests(TenantTestCase):

    def test_a_voided_reading_leaves_the_stats(self):
        from django.utils import timezone
        from Tracker.models import MeasurementDefinition, MeasurementResult, QualityReports, Steps, PartTypes
        from Tracker.services.qms.spc_ingest import collect_spc_rows
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Shaft")
        step = Steps.objects.create(tenant=self.tenant_a, name="Turn", part_type=pt)
        md = MeasurementDefinition.objects.create(tenant=self.tenant_a, label="OD", type="NUMERIC",
                                                  nominal=1, upper_tol=0.1, lower_tol=0.1, step=step)
        kept = QualityReports.objects.create(tenant=self.tenant_a, step=step, status="PASS")
        voided = QualityReports.objects.create(tenant=self.tenant_a, step=step, status="FAIL",
                                               superseded_at=timezone.now())
        for report, v in ((kept, Decimal("1.0")), (voided, Decimal("9.9"))):
            MeasurementResult.objects.create(tenant=self.tenant_a, report=report, definition=md,
                                             value_numeric=v)
        now = timezone.now()
        rows = collect_spc_rows(tenant=self.tenant_a, measurement_id=md.id,
                                start=now - timedelta(days=1), end=now + timedelta(days=1))
        self.assertEqual([r.value for r in rows], [1.0])


# --- O2: the plant's day -----------------------------------------------------------------------

class PlantDayDateFieldsTests(TenantTestCase):

    def test_a_capa_raised_in_a_new_york_evening_is_that_days(self):
        Tenant.objects.filter(pk=self.tenant_a.pk).update(default_timezone="America/New_York")
        self.tenant_a.refresh_from_db()
        evening = datetime.datetime(2026, 12, 9, 1, 30, tzinfo=dt_timezone.utc)   # 20:30 12/8 NY
        with mock.patch("django.utils.timezone.now", return_value=evening):
            capa = CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MINOR",
                                       problem_statement="x", initiated_by=self.user_a)
        capa.refresh_from_db()
        self.assertEqual(capa.initiated_date, datetime.date(2026, 12, 8))
