"""Reports hunt r1, round 3 — 2026-12-17 (batch 53). Each test failed on the code before
its change (batch 52's, 633854d5).

Root cause for 1–4: the printed reports re-derived a disposition's state themselves; they
now read ncr.disposition_reading (and the lint keeps it so). Ruling 12/17: a unit shipped
under a concession is certified "conforms except as permitted by" it.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from Tracker.models import NCR, Parts, PartsStatus, QualityReports, QuarantineDisposition, StepExecution
from Tracker.tests.base import make_disposition
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep


class _Rows(_AtAStep):

    def _moot_row(self):
        """A part scrapped under one NCR; its decision on another NCR closed moot."""
        from Tracker.services.qms.disposition import decide_disposition
        part = self._part("P-53", PartsStatus.QUARANTINED)
        other = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        scrap = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(scrap, disposition_type="SCRAP", authorized_by=self.user_a)
        other.refresh_from_db()
        self.assertEqual((other.current_state, other.moot_under_id), ("CLOSED", scrap.pk))
        return other, scrap

    def _ncr_context(self, ncr):
        from Tracker.reports.adapters.ncr import NcrAdapter
        return NcrAdapter().build_context({"id": ncr.pk}, self.user_a, self.tenant_a)


# --- 1, 2: the NCR report reads each row ------------------------------------------------------

class NcrRowTests(_Rows):

    def test_a_moot_row_prints_what_ended_the_part(self):                             # 1
        other, scrap = self._moot_row()
        NCR.objects.filter(pk=other.ncr_id).update(state="CLOSED")
        ctx = self._ncr_context(NCR.objects.get(pk=other.ncr_id))
        [row] = ctx.decisions
        self.assertTrue(row.reading.startswith(f"Moot: ended under {scrap.disposition_number}"), row.reading)
        self.assertFalse(ctx.closed_without_decision)

    def test_a_whole_lot_request_prints_as_requested(self):                           # 2
        from Tracker.models import MaterialLot
        lot = MaterialLot.objects.create(tenant=self.tenant_a, lot_number="L-53",
                                         quantity=Decimal(10), quantity_remaining=Decimal(10),
                                         unit_of_measure="EA", status="QUARANTINE",
                                         received_date=date.today())
        d = make_disposition(tenant=self.tenant_a, material_lot=lot, disposition_type="RETURN_TO_SUPPLIER",
                             decided=False)
        [row] = self._ncr_context(d.ncr).decisions
        self.assertEqual(row.reading, "Return to supplier requested — awaiting confirmation")


# --- 3, 4: the traveler and the hold tag -------------------------------------------------------

class TravelerAndTagTests(_Rows):

    def test_the_traveler_prints_a_moot_row_as_moot(self):                            # 3
        from Tracker.reports.adapters.work_order_traveler import _fmt_disposition
        other, scrap = self._moot_row()
        self.assertIn(f"Moot: ended under {scrap.disposition_number}", _fmt_disposition(other))

    def test_a_part_scrapped_with_no_decision_names_no_ncr(self):                     # 4
        from Tracker.reports.adapters.hold_tag import build_part_tag
        part = self._part("P-53S", PartsStatus.SCRAPPED)
        make_disposition(tenant=self.tenant_a, part=part, step=self.step, disposition_type="REWORK",
                         current_state="CLOSED")                 # an old rework, closed
        tag = build_part_tag(part, self.tenant_a)
        self.assertIsNone(tag.record_number)

    def test_the_hold_tag_lists_only_standing_reports(self):                          # 7
        from Tracker.reports.adapters.hold_tag import _disposition_bits
        part = self._part("P-53Q", PartsStatus.QUARANTINED)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        for n, voided in (("QR-OLD", True), ("QR-NEW", False)):
            qr = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                               status="PENDING", report_number=n)
            QualityReports.objects.filter(pk=qr.pk).update(  # tenant-safe: fixture
                status="FAIL", superseded_at=timezone.now() if voided else None)
            d.quality_reports.add(qr)
        _, _, reports = _disposition_bits(d)
        self.assertEqual(reports, ["QR-NEW"])

    def test_a_revisit_after_a_rollback_is_a_correction(self):                        # 8
        # Since reports round 4, 1: read from the cause recorded on the revisit, not the
        # neighbouring visit's ROLLED_BACK status.
        from Tracker.reports.adapters.work_order_traveler import WorkOrderTravelerAdapter
        part = self._part("P-53V", PartsStatus.IN_PROGRESS)
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step, visit_number=1,
                                     status="COMPLETED", exited_at=timezone.now(),
                                     opened_by_cause="NORMAL")
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step, visit_number=2,
                                     status="IN_PROGRESS", opened_by_cause="ROLLBACK")
        maps = WorkOrderTravelerAdapter()._trace_maps(part, self.tenant_a)
        self.assertEqual(maps[self.step.id]["revisit"], "corrected")


# --- 9: a corrected containment ----------------------------------------------------------------

class ContainmentCorrectionTests(_Rows):

    def test_the_ncr_report_prints_the_correction(self):
        from Tracker.services.qms.ncr import correct_containment, record_containment
        part = self._part("P-53C", PartsStatus.QUARANTINED)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        record_containment(d.ncr, action="Lot held", user=self.user_a)
        correct_containment(NCR.objects.get(pk=d.ncr_id), action="Lot held and re-checked",
                            reason="Wording was incomplete", user=self.user_a)
        ctx = self._ncr_context(NCR.objects.get(pk=d.ncr_id))
        self.assertEqual((ctx.containment_correction_reason, ctx.containment_original_action),
                         ("Wording was incomplete", "Lot held"))


# --- 6, 10, 11: the receiving inspection record --------------------------------------------------

class ReceivingRecordTests(_Rows):

    def _lot(self, n, status="RECEIVED", **kw):
        from Tracker.models import MaterialLot
        return MaterialLot.objects.create(tenant=self.tenant_a, lot_number=n, quantity=Decimal(10),
                                          quantity_remaining=Decimal(10), unit_of_measure="EA",
                                          status=status, received_date=date.today(), **kw)

    def test_an_unship_isnt_a_release_decision(self):                                 # 10
        # Through the services, which stamp a decision (reports round 4, 2): a raw save is
        # no decision any more.
        from Tracker.reports.adapters.receiving_inspection_record import _status_events
        from Tracker.services.mes import inventory
        lot = self._lot("L-53U", status="AWAITING_INSPECTION")
        inventory.mark_lot_accepted(lot)
        inventory.mark_lot_shipped(lot)
        inventory.unship_lot(lot)
        self.assertEqual([e.what for e in _status_events(lot)], ["Accepted"])

    def test_a_superseded_report_isnt_the_lots_inspection(self):                      # 11
        from Tracker.reports.adapters.receiving_inspection_record import (
            build_receiving_inspection_record_context)
        lot = self._lot("L-53R", status="ACCEPTED")
        for n, voided in (("QR-STAND", False), ("QR-VOID", True)):
            qr = QualityReports.objects.create(tenant=self.tenant_a, material_lot=lot, status="PENDING",
                                               report_number=n)
            QualityReports.objects.filter(pk=qr.pk).update(  # tenant-safe: fixture
                status="PASS", superseded_at=timezone.now() if voided else None)
        ctx = build_receiving_inspection_record_context(lot, self.tenant_a)
        self.assertEqual(ctx.report_number, "QR-STAND")

    def test_a_piece_of_accepted_stock_carries_its_sources_release(self):              # 6
        from Tracker.reports.adapters.receiving_inspection_record import (
            build_receiving_inspection_record_context)
        from Tracker.services.mes import inventory
        source = self._lot("L-53A", status="AWAITING_INSPECTION")
        qr = QualityReports.objects.create(tenant=self.tenant_a, material_lot=source, status="PENDING",
                                           report_number="QR-SRC")
        QualityReports.objects.filter(pk=qr.pk).update(status="PASS")  # tenant-safe: fixture
        inventory.mark_lot_accepted(source)   # the decision, stamped (reports round 4, 2)
        piece = self._lot("L-53A-1", status="ACCEPTED", parent_lot=source, follows_parent=False)
        ctx = build_receiving_inspection_record_context(piece, self.tenant_a)
        self.assertTrue(any("released as part of L-53A" in e.what for e in ctx.events),
                        [e.what for e in ctx.events])


# --- 12: training renewed -----------------------------------------------------------------------

class TrainingRenewedTests(_Rows):

    def test_a_renewed_record_isnt_counted_expired(self):
        from Tracker.models import TrainingRecord, TrainingType
        from Tracker.reports.adapters.training_record import TrainingRecordAdapter
        tt = TrainingType.objects.create(tenant=self.tenant_a, name="Brazing")
        today = date.today()
        TrainingRecord.objects.create(tenant=self.tenant_a, user=self.user_a, training_type=tt,
                                      completed_date=today - timedelta(days=400),
                                      expires_date=today - timedelta(days=35))
        TrainingRecord.objects.create(tenant=self.tenant_a, user=self.user_a, training_type=tt,
                                      completed_date=today - timedelta(days=30),
                                      expires_date=today + timedelta(days=335))
        ctx = TrainingRecordAdapter().build_context({"user_id": self.user_a.pk}, self.user_a, self.tenant_a)
        self.assertEqual(ctx.expired_count, 0)
        self.assertIn("RENEWED", [r.status for r in ctx.records])


# --- 5, 13: shipment documents ------------------------------------------------------------------

class ShipmentDocumentTests(_Rows):

    def _shipment(self, *parts):
        from Tracker.models import Companies, CustomerShipment
        customer = Companies.objects.create(tenant=self.tenant_a, name="Fleet 53", is_customer=True)
        shipment = CustomerShipment.objects.create(tenant=self.tenant_a, customer=customer)
        Parts.objects.filter(pk__in=[p.pk for p in parts]).update(customer_shipment=shipment)
        return shipment

    def test_a_unit_shipped_under_a_concession_is_certified_except_as_permitted(self):   # 13
        from Tracker.reports.adapters.shipment_documents import build_shipment_document_context
        from Tracker.services.qms.disposition import decide_disposition
        part = self._part("P-53K", PartsStatus.QUARANTINED)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "ENG-53"})
        Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.SHIPPED)
        ctx = build_shipment_document_context(self._shipment(part), self.tenant_a, None,
                                              certifiable_only=True)
        [line] = ctx.concessions
        self.assertIn(d.disposition_number, line.permitted_by)
        self.assertIn("ref ENG-53", line.permitted_by)


from Tracker.tests.test_reman_r4_1216 import _Pool  # noqa: E402


class DeclinedUnitPackingTests(_Pool):

    def test_a_declined_unit_isnt_listed_as_repaired_without_its_declines(self):      # 5
        from Tracker.models import Companies, Core, CustomerShipment
        from Tracker.reports.adapters.shipment_documents import build_shipment_document_context
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        Core.objects.filter(pk=core.pk).update(status="DECLINED", declined_repair_codes=["HSG-X"])
        customer = Companies.objects.create(tenant=self.tenant, name="Fleet 53R", is_customer=True)
        shipment = CustomerShipment.objects.create(tenant=self.tenant, customer=customer)
        Parts.objects.filter(pk=core.part_id).update(customer_shipment=shipment)
        ctx = build_shipment_document_context(shipment, self.tenant, None, certifiable_only=False)
        self.assertEqual(ctx.declined_work, [])
        self.assertEqual(ctx.work_done, "returned unrepaired")
