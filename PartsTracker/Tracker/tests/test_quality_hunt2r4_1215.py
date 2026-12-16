"""Quality hunt part 2, round 4 — 2026-12-15 (batch 40). Each test failed on the code
before its fix.

1: a delivery carried out (returned, scrapped) empties its following pieces too, and a
replacement is expected for the whole delivery. 3: a lot's decision is final once carried
out; a QA manager corrects a wrong entry on an untouched lot, recorded as a correction.
6: a permitted whole-lot reject on a lot with an open request confirms it. 7: stock on
hold isn't rejected through receiving; its remainder is.
2: a piece still following its delivery isn't held on its own. 4: a counted lot whose
verdict goes back to Pending takes its count back, and a switch it tipped is reverted,
on the record. 5: a Z1.9 sample that is the whole lot is judged piece by piece against
spec. 8: releasing an expired remainder holds it rather than failing.
"""
from datetime import date, timedelta
from decimal import Decimal

from Tracker.tests.base import TenantTestCase, make_disposition
from Tracker.tests.test_receiving_hunt_1110 import _Fixture as _HuntFixture
from Tracker.tests.test_receiving_review_1001 import _Fixture


class _Lots(_Fixture):

    def _delivery(self, status="REJECTED"):
        """A 100-piece delivery: the head with 90, a 10-piece piece still following it."""
        from Tracker.models import MaterialLot
        head = self._lot("D-40", status=status, qty="100", erp_po_number="4700", erp_po_line="10")
        MaterialLot.objects.filter(pk=head.pk).update(quantity_remaining=Decimal(90))  # tenant-safe: fixture
        head.refresh_from_db()
        piece = MaterialLot.objects.create(
            tenant=self.tenant, lot_number="D-40-1", material=self.seal, supplier=self.acme,
            quantity=Decimal(10), quantity_remaining=Decimal(10), unit_of_measure="EA",
            status=status, received_date=date.today(), parent_lot=head, follows_parent=True)
        return head, piece

    def _disposition(self, lot, kind, **kw):
        return make_disposition(tenant=self.tenant, material_lot=lot, disposition_type=kind,
                                quantity=Decimal(100), current_state="IN_PROGRESS",
                                severity="MINOR", **kw)


# --- 1 ---------------------------------------------------------------------------------------

class DeliveryEmptiesItsPiecesTests(_Lots):

    def test_shipping_back_empties_the_pieces_and_expects_the_whole_delivery(self):
        from Tracker.models import MaterialLot
        from Tracker.services.qms.lot_reject import ship_back
        head, piece = self._delivery()
        self._disposition(head, "RETURN_TO_SUPPLIER")
        ship_back(head, self.user, replacement_promised_date=date.today() + timedelta(days=7))
        piece.refresh_from_db()
        self.assertEqual((piece.status, piece.quantity_remaining), ("RETURNED", Decimal(0)))
        replacement = MaterialLot.objects.get(replaces=head)
        self.assertEqual(replacement.quantity, Decimal(100))

    def test_a_scrap_empties_the_pieces(self):
        from Tracker.services.qms.lot_reject import apply_disposition_to_lot
        head, piece = self._delivery()
        apply_disposition_to_lot(self._disposition(head, "SCRAP"))
        piece.refresh_from_db()
        self.assertEqual((piece.status, piece.quantity_remaining), ("SCRAPPED", Decimal(0)))


# --- 3 ---------------------------------------------------------------------------------------

class LotDecisionIsFinalTests(_Lots):

    def _decided(self, kind):
        from Tracker.services.qms.disposition import decide_disposition
        lot = self._lot("F-40", status="REJECTED", qty="50")
        d = self._disposition(lot, "", decided=False)
        d.quantity = Decimal(50)
        d.save(update_fields=["quantity"])
        decide_disposition(d, disposition_type=kind, authorized_by=self.user,
                           customer_approval={"reference": "CONC-40"})
        d.refresh_from_db()
        lot.refresh_from_db()
        return lot, d

    def test_a_re_decide_after_use_as_is_is_refused(self):
        from Tracker.services.qms.disposition import decide_disposition
        lot, d = self._decided("USE_AS_IS")
        self.assertEqual(lot.status, "ACCEPTED")
        with self.assertRaisesMessage(ValueError, "has been carried out on lot F-40"):
            decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user)

    def test_a_correction_from_scrap_to_return_is_recorded(self):
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import QuarantineDisposition, RecordEdit
        from Tracker.services.qms.disposition import correct_lot_decision
        lot, d = self._decided("SCRAP")
        self.assertEqual((lot.status, lot.quantity_remaining), ("SCRAPPED", Decimal(0)))
        correct_lot_decision(d, disposition_type="RETURN_TO_SUPPLIER", user=self.user,
                             reason="Picked the wrong outcome")
        lot.refresh_from_db()
        d.refresh_from_db()
        self.assertEqual((lot.status, lot.quantity_remaining), ("REJECTED", Decimal(50)))
        self.assertEqual(d.disposition_type, "RETURN_TO_SUPPLIER")
        self.assertIn("Corrected from Scrap", d.resolution_notes)
        self.assertTrue(RecordEdit.objects.filter(
            content_type=ContentType.objects.get_for_model(QuarantineDisposition),
            object_id=d.id, field_name="disposition_type", old_value="SCRAP").exists())

    def test_a_correction_restores_what_the_decision_covered_not_the_delivery(self):
        """Round 4 hunt: a 100 lot, 10 split off on a reject of their own, 90 scrapped —
        corrected to use as is, it has 90, not the delivery's 100."""
        from Tracker.models import MaterialLot
        from Tracker.services.qms.disposition import correct_lot_decision, decide_disposition
        lot = self._lot("P-40", status="REJECTED", qty="100")
        MaterialLot.objects.filter(pk=lot.pk).update(quantity_remaining=Decimal(90))  # tenant-safe: fixture
        piece = MaterialLot.objects.create(
            tenant=self.tenant, lot_number="P-40-1", material=self.seal, supplier=self.acme,
            quantity=Decimal(10), quantity_remaining=Decimal(10), unit_of_measure="EA",
            status="REJECTED", received_date=date.today(), parent_lot=lot)
        self._disposition(piece, "RETURN_TO_SUPPLIER")               # the partial reject's own
        d = self._disposition(lot, "", decided=False)
        d.quantity = Decimal(90)
        d.save(update_fields=["quantity"])
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user)
        d.refresh_from_db()
        correct_lot_decision(d, disposition_type="USE_AS_IS", user=self.user,
                             reason="Concession agreed after all",
                             customer_approval={"reference": "CONC-90"})
        lot.refresh_from_db()
        self.assertEqual((lot.status, lot.quantity_remaining), ("ACCEPTED", Decimal(90)))

    def test_a_correction_after_a_draw_is_refused(self):
        from Tracker.models import MaterialLot
        from Tracker.services.qms.disposition import correct_lot_decision
        lot, d = self._decided("USE_AS_IS")
        MaterialLot.objects.filter(pk=lot.pk).update(quantity_remaining=Decimal(45))  # tenant-safe: a draw
        with self.assertRaises(ValueError):
            correct_lot_decision(d, disposition_type="SCRAP", user=self.user, reason="Wrong")


# --- 7 ---------------------------------------------------------------------------------------

class HeldStockRejectTests(_Lots):

    def _held_stock(self):
        from Tracker.services.qms import receiving_inspection as ri
        lot = self._lot("S-40", status="ACCEPTED", qty="30")
        ri.place_manual_hold(lot, self.user, "Suspect plating")
        lot.refresh_from_db()
        return lot

    def test_held_stock_isnt_rejected_through_receiving(self):
        from Tracker.models import QualityReports
        from Tracker.services.qms.lot_reject import reject_lot
        lot = self._held_stock()
        report = QualityReports.objects.create(tenant=self.tenant, material_lot=lot, status="PENDING")
        with self.assertRaisesMessage(ValueError, "stock on hold"):
            reject_lot(report, self.user, whole_lot=True)

    def test_held_stock_rejects_as_a_remainder(self):
        from Tracker.services.qms.lot_reject import reject_remainder
        lot = self._held_stock()
        lot, _ = reject_remainder(lot, self.user)
        lot.refresh_from_db()
        self.assertEqual((lot.status, lot.held_from), ("REJECTED", ""))


# --- 2, 6, 8: through receiving --------------------------------------------------------------

class ReceivingRound4Tests(_HuntFixture):

    def test_a_following_piece_isnt_held_on_its_own(self):                             # 2
        from Tracker.services.mes.material_lot import split_material_lot
        from Tracker.services.qms import receiving_inspection as ri
        lot = self._lot()
        piece = split_material_lot(lot, Decimal(20), reason="Two boxes")
        piece.refresh_from_db()
        self.assertTrue(piece.follows_parent)
        with self.assertRaisesMessage(ValueError, f"follows delivery {lot.lot_number}"):
            ri.place_manual_hold(piece, self.qa, "Suspect box")

    def test_a_permitted_reject_confirms_the_open_request(self):                      # 6
        from Tracker.models import QuarantineDisposition
        from Tracker.services.qms.lot_reject import reject_lot
        lot = self._lot()
        report = self._report(lot)
        reject_lot(report, self.inspector, whole_lot=True)           # a request
        lot.refresh_from_db()
        _lot, _d, outcome = reject_lot(report, self.qa, whole_lot=True)
        self.assertEqual(outcome, "WHOLE_LOT")
        self.assertEqual(QuarantineDisposition.objects.filter(material_lot=lot).count(), 1)
        lot.refresh_from_db()
        self.assertEqual(lot.status, "REJECTED")

    def test_a_declined_request_isnt_reopened(self):                                  # 3 (hunt)
        from Tracker.models import QuarantineDisposition
        from Tracker.services.qms import receiving_inspection as ri
        from Tracker.services.qms.disposition import reopen_disposition
        from Tracker.services.qms.lot_reject import reject_lot
        lot = self._lot()
        reject_lot(self._report(lot), self.inspector, whole_lot=True)   # a request
        lot.refresh_from_db()
        ri.release_hold(lot, self.qa, "Within tolerance after all",
                        code="WHOLE_LOT_REJECT_REQUESTED")             # declined
        d = QuarantineDisposition.objects.get(material_lot=lot)
        self.assertEqual(d.current_state, "CLOSED")
        with self.assertRaisesMessage(ValueError, "raise a new reject request"):
            reopen_disposition(d, self.qa, "Should have been rejected")

    def test_releasing_an_expired_remainder_holds_it(self):                           # 8
        from unittest import mock
        from Tracker.services.qms import lot_holds
        from Tracker.services.qms import receiving_inspection as ri
        from Tracker.services.qms.lot_reject import reject_lot
        lot = self._lot()
        report = self._report(lot)
        ri.place_manual_hold(lot, self.qa, "Paperwork query")
        lot.refresh_from_db()
        reject_lot(report, self.qa, rejected_quantity=Decimal(10))   # partial: the rest stays held
        lot.refresh_from_db()
        with mock.patch("Tracker.services.life_tracking.shelf_life.is_lot_shelf_life_expired",
                        return_value=True):
            ri.release_hold(lot, self.qa, "Paperwork arrived")
        lot.refresh_from_db()
        self.assertEqual(lot.status, "QUARANTINE")
        self.assertIn(ri.HOLD_SHELF_LIFE_EXPIRED, lot_holds.holds(lot))


# --- 4: a withdrawn verdict takes its switching count back ------------------------------------

class WithdrawnVerdictTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.models import Companies, PartTypes, SamplingRuleSet, Steps
        self.supplier = Companies.objects.create(tenant=self.tenant_a, name="GLD", description="")
        self.part_type = PartTypes.objects.create(tenant=self.tenant_a, name="Gear")
        self.step = Steps.objects.create(tenant=self.tenant_a, name="Receiving Inspection",
                                         part_type=self.part_type, step_type="RECEIVING")
        SamplingRuleSet.objects.create(
            tenant=self.tenant_a, part_type=self.part_type, step=self.step, supplier=self.supplier,
            name="Receiving Z1.4", active=True, aql=Decimal("1.0"), inspection_level="II",
            severity="NORMAL", strategy="Z14")
        self._seq = 0

    def _report(self, status, **kw):
        from Tracker.models import MaterialLot, QualityReports
        self._seq += 1
        lot = MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number=f"W-{self._seq}", received_date=date(2026, 1, 1),
            received_by=self.user_a, quantity=Decimal(500), quantity_remaining=Decimal(500),
            unit_of_measure="EA", status="AWAITING_INSPECTION", material_type=self.part_type,
            supplier=self.supplier)
        return QualityReports.objects.create(
            tenant=self.tenant_a, material_lot=lot, step=self.step, status=status,
            sample_size=50, accept_number=2, reject_number=3, detected_by=self.user_a, **kw)

    def _severity(self):
        from Tracker.models import SamplingSeverityState
        st = SamplingSeverityState.objects.filter(step=self.step, supplier=self.supplier).first()
        return st.severity if st else "NORMAL"

    def test_a_corrected_fail_reverts_the_switch_it_tipped_on_the_record(self):
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import RecordEdit, SamplingSeverityState
        from Tracker.services.qms import severity_switching as sw
        from Tracker.services.qms.receiving_inspection import evaluate_lot_acceptance
        sw.update_after_lot(self._report("FAIL", defectives_found=3))     # one reject
        tipping = self._report("PENDING", defectives_found=3)
        evaluate_lot_acceptance(tipping)                                   # the second: tightened
        self.assertEqual(self._severity(), "TIGHTENED")
        tipping.defectives_found = None                                    # the count was a typo
        tipping.save(update_fields=["defectives_found"])
        evaluate_lot_acceptance(tipping)       # no user here: the inspector is named
        tipping.refresh_from_db()
        self.assertEqual((tipping.status, tipping.counted_outcome), ("PENDING", ""))
        self.assertEqual(self._severity(), "NORMAL")
        state = SamplingSeverityState.objects.get(step=self.step, supplier=self.supplier)
        self.assertEqual(state.recent_outcomes, ["R"])
        self.assertTrue(RecordEdit.objects.filter(
            content_type=ContentType.objects.get_for_model(SamplingSeverityState),
            object_id=state.id, field_name="severity", old_value="TIGHTENED").exists())


# --- 5: a Z1.9 sample that is the whole lot ---------------------------------------------------

class WholeLotVariablesTests(TenantTestCase):

    def test_a_sample_that_is_the_lot_is_judged_against_spec(self):
        from Tracker.models import (MaterialLot, MeasurementDefinition, MeasurementResult,
                                    PartTypes, QualityReports, Steps)
        from Tracker.services.qms.receiving_inspection import _evaluate_variables_lot
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pin")
        step = Steps.objects.create(tenant=self.tenant_a, name="Receiving", part_type=pt,
                                    step_type="RECEIVING")
        od = MeasurementDefinition.objects.create(tenant=self.tenant_a, step=step, label="OD",
                                                  type="NUMERIC", nominal=10, upper_tol=1, lower_tol=1)
        lot = MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number="Z19-3", received_date=date(2026, 1, 1),
            quantity=Decimal(3), quantity_remaining=Decimal(3), unit_of_measure="EA",
            status="AWAITING_INSPECTION", material_type=pt)
        report = QualityReports.objects.create(
            tenant=self.tenant_a, material_lot=lot, step=step, status="PENDING", sample_size=3,
            acceptability_constant_k=1.5, variables_characteristic=od)
        # Every piece in spec, but spread wide: x̄/s vs k for n=3 would reject the lot.
        for sn, v in ((1, 10.9), (2, 10.95), (3, 9.1)):
            MeasurementResult.objects.create(tenant=self.tenant_a, report=report, definition=od,
                                             value_numeric=v, sample_number=sn, created_by=self.user_a)
        _evaluate_variables_lot(report)
        report.refresh_from_db()
        self.assertEqual(report.status, "PASS")
