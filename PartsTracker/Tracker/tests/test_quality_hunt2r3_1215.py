"""Quality hunt part 2, round 3 — 2026-12-15 (batch 36). Each test failed on the code
before its fix.

User ruling (12/15): a person's release of a receiving hold stands unless the lapse is
for that lot's own part type.
"""
import datetime
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from Tracker.models import Companies, MaterialLot, MeasurementDefinition, PartTypes, QualityReports
from Tracker.services.qms import lot_holds
from Tracker.services.qms import receiving_inspection as ri
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_receiving_inspection import _ReceivingFixtureMixin


class _R(_ReceivingFixtureMixin, TenantTestCase):

    def setUp(self):
        super().setUp()
        self._build_fixtures()
        self.supplier = Companies.objects.create(tenant=self.tenant_a, name="Acme", is_supplier=True)

    def _lot(self, number, status="RECEIVED", qty=10, part_type=None):
        return MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number=number, received_date=datetime.date(2026, 1, 1),
            received_by=self.user_a, quantity=Decimal(qty), quantity_remaining=Decimal(qty),
            unit_of_measure="EA", status=status, material_type=part_type or self.part_type,
            supplier=self.supplier)

    def _inspector(self):
        from Tracker.models import User
        return User.objects.create_user(username="insp", password="pw", tenant=self.tenant_a)

    def _under_inspection(self, number, qty=10):
        lot = self._lot(number, qty=qty)
        report = ri.open_inspection(lot, self.user_a)
        lot.refresh_from_db()
        return lot, report

    def _expire(self, lot):
        from Tracker.services.life_tracking.shelf_life import attach_shelf_life
        today = timezone.localdate()
        MaterialLot.objects.filter(pk=lot.pk).update(
            manufacture_date=today - timedelta(days=400), expiration_date=today - timedelta(days=5))
        lot.refresh_from_db()
        attach_shelf_life(lot)


# --- 1: a split piece at the dock follows its delivery --------------------------------------

class SplitPieceAtTheDockTests(_R):

    def test_suspending_and_granting_skip_a_following_piece(self):
        from Tracker.services.mes.material_lot import split_material_lot
        from Tracker.services.qms import supplier_qualification as sq
        lot = self._lot("L-SPLIT")
        child = split_material_lot(lot, Decimal(3), reason="to the lab")
        self.assertTrue(child.follows_parent)
        PartTypes.objects.filter(pk=self.part_type.pk).update(requires_supplier_qualification=True)
        held = ri.hold_supplier_lots_at_dock(self.supplier)
        self.assertEqual([l.pk for l in held], [lot.pk])
        qual = sq.open_qualification(supplier=self.supplier, part_type=self.part_type, user=self.user_a)
        sq.grant(qual, user=self.user_a)
        child.refresh_from_db()
        self.assertFalse(QualityReports.objects.filter(material_lot=child).exists())


# --- 2: a person's release stands against an unrelated lapse --------------------------------

class PersonsReleaseStandsTests(_R):

    def test_an_unrelated_lapse_leaves_a_released_lot_alone(self):
        from Tracker.services.qms import supplier_qualification as sq
        other = PartTypes.objects.create(tenant=self.tenant_a, name="Shaft")
        PartTypes.objects.filter(pk=self.part_type.pk).update(requires_supplier_qualification=True)
        self.part_type.refresh_from_db()
        lot = self._lot("L-REL")
        ri.route_received_lot(lot, self.user_a)
        lot.refresh_from_db()
        self.assertEqual(lot_holds.holds(lot), [ri.HOLD_SUPPLIER_UNQUALIFIED])
        ri.release_hold(lot, self.user_a, "Accepted on deviation D-12")
        lot.refresh_from_db()
        self.assertEqual(lot.status, "AWAITING_INSPECTION")
        qual = sq.open_qualification(supplier=self.supplier, part_type=other, user=self.user_a)
        sq.grant(qual, user=self.user_a)
        sq.suspend(qual, user=self.user_a, reason="Audit finding on shafts")
        lot.refresh_from_db()
        self.assertEqual((lot.status, lot_holds.holds(lot)), ("AWAITING_INSPECTION", []))


# --- 3: a grant with dates is parsed, not compared as text ----------------------------------

class GrantWithDatesTests(_R):

    def test_granting_with_an_expiry_through_the_api(self):
        from Tracker.services.qms import supplier_qualification as sq
        qual = sq.open_qualification(supplier=self.supplier, part_type=self.part_type, user=self.user_a)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'approve_supplierqualification', 'view_supplierqualification', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        resp = self.client.post(f"/api/SupplierQualifications/{qual.id}/grant/",
                                {"conditional": "false", "expiry_date": "2099-01-01"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        qual.refresh_from_db()
        self.assertEqual((qual.status, qual.expiry_date), ("APPROVED", datetime.date(2099, 1, 1)))

    def test_a_part_approval_grant_with_an_expiry_through_the_api(self):
        from Tracker.services.qms import part_approval as pa
        approval = pa.open_approval(part_type=self.part_type, supplier=self.supplier, user=self.user_a)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'approve_partapproval', 'view_partapproval', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        resp = self.client.post(f"/api/PartApprovals/{approval.id}/grant/",
                                {"expiry_date": "2099-01-01"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)


# --- 4: a partial reject's held remainder is accepted when its hold clears ------------------

class PartialRejectRemainderTests(_R):

    def test_an_expired_remainder_is_accepted_once_extended(self):
        from Tracker.services.life_tracking.shelf_life import extend_shelf_life
        from Tracker.services.qms.lot_reject import reject_lot
        lot, report = self._under_inspection("L-PART")
        self._expire(lot)
        reject_lot(report, self.user_a, rejected_quantity=Decimal(2), description="Burrs")
        lot.refresh_from_db()
        self.assertEqual((lot.status, lot_holds.holds(lot)), ("QUARANTINE", [ri.HOLD_SHELF_LIFE_EXPIRED]))
        extend_shelf_life(lot, timezone.localdate() + timedelta(days=60), "Re-tested",
                          approved_by=self.user_a)
        lot.refresh_from_db()
        self.assertEqual(lot.status, "ACCEPTED")


# --- 5, 7: a requested whole-lot reject decided on its disposition; one request at a time ---

class WholeLotRequestTests(_R):

    def _requested(self, number):
        from Tracker.services.qms.lot_reject import reject_lot
        lot, report = self._under_inspection(number)
        _, disposition, outcome = reject_lot(report, self._inspector(), whole_lot=True,
                                             description="Wrong alloy")
        self.assertEqual(outcome, "WHOLE_LOT_REQUESTED")
        return lot, report, disposition

    def test_deciding_the_disposition_rejects_the_lot_and_closes_the_inspection(self):
        from Tracker.services.qms.disposition import decide_disposition
        lot, report, disposition = self._requested("L-REQ")
        decide_disposition(disposition, disposition_type="RETURN_TO_SUPPLIER", authorized_by=self.user_a)
        lot.refresh_from_db()
        report.refresh_from_db()
        self.assertEqual((lot.status, lot_holds.holds(lot), report.status), ("REJECTED", [], "FAIL"))
        self.assertIsNone(ri.receiving_execution(lot))

    def test_use_as_is_accepts_it_and_closes_the_inspection(self):
        from Tracker.services.qms.disposition import decide_disposition
        lot, report, disposition = self._requested("L-UAI")
        decide_disposition(disposition, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           notes="Concession C-7", customer_approval={"reference": "C-7"})
        lot.refresh_from_db()
        self.assertEqual((lot.status, lot_holds.holds(lot)), ("ACCEPTED", []))
        self.assertIsNone(ri.receiving_execution(lot))

    def test_a_second_request_is_refused_while_one_is_open(self):
        from Tracker.services.qms.lot_reject import reject_lot
        lot, report, _ = self._requested("L-TWICE")
        with self.assertRaises(ValueError):
            reject_lot(report, self._inspector2(), whole_lot=True, description="Again")

    def _inspector2(self):
        from Tracker.models import User
        return User.objects.create_user(username="insp2", password="pw", tenant=self.tenant_a)


# --- 6: no readings once the lot is decided --------------------------------------------------

class NoReadingsAfterTheDecisionTests(_R):

    def test_a_decided_lot_takes_no_more_readings(self):
        lot, report = self._under_inspection("L-DONE")
        QualityReports.objects.filter(pk=report.pk).update(status="PASS")
        MaterialLot.objects.filter(pk=lot.pk).update(status="ACCEPTED")
        report.refresh_from_db()
        units = [{"sample_number": 1, "measurements": [{"definition": str(self.char.id),
                                                        "value_pass_fail": "FAIL"}]}]
        for record in (lambda: ri.record_sample_units(report, units, self.user_a),
                       lambda: ri.record_bulk(report, 3, self.user_a)):
            with self.assertRaises(ValueError):
                record()


# --- 8: Z1.9 on a lot of one -----------------------------------------------------------------

class VariablesLotOfOneTests(_R):

    def test_a_one_piece_lot_is_judged_against_its_limits(self):
        from Tracker.models import StepMeasurementRequirement
        bore = MeasurementDefinition.objects.create(
            tenant=self.tenant_a, step=self.recv_step, label="Bore", type="NUMERIC",
            nominal=Decimal("10"), upper_tol=Decimal("0.1"), lower_tol=Decimal("0.1"))
        StepMeasurementRequirement.objects.get_or_create(step=self.recv_step, measurement=bore)
        for value, verdict in (("10.05", "PASS"), ("10.5", "FAIL")):
            with self.subTest(value=value):
                lot = self._lot(f"L-ONE-{value}", status="AWAITING_INSPECTION", qty=1)
                report = QualityReports.objects.create(
                    tenant=self.tenant_a, material_lot=lot, step=self.recv_step, status="PENDING",
                    sample_size=1, accept_number=0, reject_number=1,
                    acceptability_constant_k=Decimal("1.5"), variables_characteristic=bore)
                ri.record_sample_units(report, [{"sample_number": 1, "measurements": [
                    {"definition": str(bore.id), "value_numeric": value}]}], self.user_a)
                report.refresh_from_db()
                self.assertEqual(report.status, verdict)
