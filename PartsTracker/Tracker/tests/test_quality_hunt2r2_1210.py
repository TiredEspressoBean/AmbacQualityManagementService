"""Quality hunt part 2, round 2 — 2026-12-10 (batch 29). Each test failed on the code
before its fix.

Q1: a held lot goes back to where it was held from when its last hold clears — stock to
stock, a lot mid-inspection to that same inspection — whichever path clears it (the lot
twin of a part's status_before_quarantine). Q2: a lot counts once for Z1.4 switching, as
its final verdict. Q3: a Z1.9 verdict syncs its NCR as an attribute one does. Q4: the
record-inspection endpoint can't decide a lot on one reading. Q5: a QA-gated step whose
substeps were all deleted reaches sign-off.
"""
import datetime
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from Tracker.models import (
    Companies, MaterialLot, MeasurementDefinition, MeasurementResult, QualityReports,
    SamplingSeverityState,
)
from Tracker.services.qms import lot_holds
from Tracker.services.qms import receiving_inspection as ri
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_qa_step_signoff import QaStepSignoffTests
from Tracker.tests.test_receiving_inspection import _ReceivingFixtureMixin


class _R(_ReceivingFixtureMixin, TenantTestCase):

    def setUp(self):
        super().setUp()
        self._build_fixtures()
        self.supplier = Companies.objects.create(tenant=self.tenant_a, name="Acme", is_supplier=True)

    def _report(self, n, ac, re, **kw):
        lot = self._make_lot(status="AWAITING_INSPECTION", qty=str(100 + n + ac))
        return QualityReports.objects.create(
            tenant=self.tenant_a, material_lot=lot, step=self.recv_step, status="PENDING",
            sample_size=n, accept_number=ac, reject_number=re, **kw)

    def _units(self, *pairs):
        d = str(self.char.id)
        return [{"sample_number": sn, "measurements": [{"definition": d, "value_pass_fail": v}]}
                for sn, v in pairs]


# --- Q1: held stock round-trips -------------------------------------------------------------

class HeldLotRoundTripTests(_R):

    def _stock(self, status, number):
        return MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number=number, received_date=datetime.date(2026, 1, 1),
            received_by=self.user_a, quantity=Decimal(10), quantity_remaining=Decimal(10),
            unit_of_measure="EA", status=status, material_type=self.part_type,
            supplier=self.supplier)

    def _mid_inspection(self, number):
        lot = self._stock("RECEIVED", number)
        ri.open_inspection(lot, self.user_a)
        lot.refresh_from_db()
        self.assertEqual(lot.status, "AWAITING_INSPECTION")
        return lot

    def _expire(self, lot):
        from Tracker.services.life_tracking.shelf_life import attach_shelf_life
        today = timezone.localdate()
        MaterialLot.objects.filter(pk=lot.pk).update(
            manufacture_date=today - timedelta(days=400), expiration_date=today - timedelta(days=5))
        lot.refresh_from_db()
        attach_shelf_life(lot)
        self.assertTrue(ri.hold_if_expired(lot))
        lot.refresh_from_db()
        self.assertEqual(lot.status, "QUARANTINE")
        return lot

    def _extend(self, lot):
        from Tracker.services.life_tracking.shelf_life import extend_shelf_life
        extend_shelf_life(lot, timezone.localdate() + timedelta(days=60), "Re-tested",
                          approved_by=self.user_a)

    def _clear_paths(self):
        """(name, hold it, clear it) — every way a lot's last hold clears."""
        def coc_hold(lot):
            lot_holds.hold(lot, ri.HOLD_AWAITING_COC)   # the item doesn't ask for one
        def supplier_hold(lot):
            lot_holds.hold(lot, ri.HOLD_SUPPLIER_UNQUALIFIED)   # the part doesn't need one
        return (
            ("release_hold", self._expire, lambda lot: ri.release_hold(lot, self.user_a, "Re-tested OK")),
            ("extend_shelf_life", self._expire, self._extend),
            ("reevaluate_hold", coc_hold, lambda lot: ri.reevaluate_hold(lot, self.user_a)),
            ("supplier release", supplier_hold,
             lambda lot: ri.release_supplier_lots_at_dock(self.supplier, self.user_a)),
        )

    def test_stock_goes_back_to_stock_whichever_path_clears_it(self):
        for origin in ("ACCEPTED", "IN_USE"):
            for name, hold_it, clear_it in self._clear_paths():
                with self.subTest(origin=origin, path=name):
                    lot = self._stock(origin, f"L-{origin}-{name}")
                    hold_it(lot)
                    lot.refresh_from_db()
                    self.assertEqual(lot.status, "QUARANTINE")
                    clear_it(lot)
                    lot.refresh_from_db()
                    self.assertEqual((lot.status, lot_holds.holds(lot), lot.quality_reports.count()),
                                     (origin, [], 0))

    def test_a_lot_held_mid_inspection_goes_back_to_that_inspection(self):
        for name, hold_it, clear_it in self._clear_paths():
            with self.subTest(path=name):
                lot = self._mid_inspection(f"L-MID-{name}")
                hold_it(lot)
                clear_it(lot)
                lot.refresh_from_db()
                self.assertEqual(lot.status, "AWAITING_INSPECTION")
                self.assertEqual(lot.quality_reports.count(), 1)
                from Tracker.models import StepExecution
                self.assertEqual(StepExecution.objects.filter(subject_id=lot.id).count(), 1)

    def test_expired_stock_held_overnight_is_held_not_awaiting_inspection(self):
        from Tracker.services.core.attention import _held_lots
        from Tracker.services.qms.incoming_inspection import awaiting_inspection
        from Tracker.tasks import hold_expired_stock
        lot = self._stock("ACCEPTED", "L-NIGHT")
        today = timezone.localdate()
        MaterialLot.objects.filter(pk=lot.pk).update(
            manufacture_date=today - timedelta(days=400), expiration_date=today - timedelta(days=5))
        lot.refresh_from_db()
        from Tracker.services.life_tracking.shelf_life import attach_shelf_life
        attach_shelf_life(lot)
        hold_expired_stock()
        lot.refresh_from_db()
        self.assertEqual(lot.status, "QUARANTINE")
        self.assertNotIn(lot.pk, set(awaiting_inspection(MaterialLot.objects).values_list("pk", flat=True)))
        self.assertIn(str(lot.pk), [i.object_id for i in _held_lots(self.tenant_a, self.user_a)])
        self.assertIn(lot.pk, set(MaterialLot.objects.filter(status="QUARANTINE")   # the Held tab
                                  .values_list("pk", flat=True)))

    def test_held_stock_isnt_at_the_dock(self):
        self.part_type.requires_supplier_qualification = True
        self.part_type.save(update_fields=["requires_supplier_qualification"])
        lot = self._expire(self._stock("ACCEPTED", "L-DOCK"))
        ri.hold_supplier_lots_at_dock(self.supplier)
        lot.refresh_from_db()
        self.assertEqual(lot_holds.holds(lot), [ri.HOLD_SHELF_LIFE_EXPIRED])


# --- Q2: one lot counts once, as its final verdict --------------------------------------------

class SwitchingCountsTheFinalVerdictTests(_R):

    def setUp(self):
        super().setUp()
        self.ruleset.strategy = "Z14"
        self.ruleset.save(update_fields=["strategy"])

    def _state(self):
        return SamplingSeverityState.objects.get(step=self.recv_step)

    def test_a_corrected_typo_counts_once(self):
        report = self._report(2, 0, 1)
        ri.record_sample_units(report, self._units((1, "FAIL")), self.user_a)       # FAIL
        ri.record_sample_units(report, self._units((1, "PASS")), self.user_a)       # PENDING
        ri.record_sample_units(report, self._units((1, "PASS"), (2, "PASS")), self.user_a)
        report.refresh_from_db()
        self.assertEqual(report.status, "PASS")
        state = self._state()
        self.assertEqual((state.recent_outcomes, state.lots_in_regime, state.rejects_in_regime),
                         (["A"], 1, 0))

    def test_a_typo_corrected_straight_to_pass_counts_the_pass(self):
        report = self._report(2, 0, 1)
        ri.record_sample_units(report, self._units((1, "FAIL"), (2, "PASS")), self.user_a)
        ri.record_sample_units(report, self._units((1, "PASS"), (2, "PASS")), self.user_a)
        state = self._state()
        self.assertEqual((state.recent_outcomes, state.consecutive_accepts, state.rejects_in_regime),
                         (["A"], 1, 0))

    def test_pass_then_fail_recounts(self):
        report = self._report(2, 0, 1)
        ri.record_sample_units(report, self._units((1, "PASS"), (2, "PASS")), self.user_a)
        ri.record_sample_units(report, self._units((1, "FAIL"), (2, "PASS")), self.user_a)
        state = self._state()
        self.assertEqual((state.recent_outcomes, state.consecutive_accepts,
                          state.lots_in_regime, state.rejects_in_regime), (["R"], 0, 1, 1))

    def test_a_whole_lot_reject_after_a_passing_sample_counts_as_a_reject(self):
        report = self._report(2, 0, 1)
        ri.record_sample_units(report, self._units((1, "PASS"), (2, "PASS")), self.user_a)
        ri.reject(report, self.user_a)
        state = self._state()
        self.assertEqual((state.recent_outcomes, state.lots_in_regime), (["R"], 1))


# --- Q3: a Z1.9 verdict syncs its NCR ------------------------------------------------------------

class VariablesVerdictSyncsItsNcrTests(_R):

    def test_a_corrected_variables_fail_closes_its_undecided_ncr(self):
        from Tracker.services.qms.ncr import raise_ncr
        bore = MeasurementDefinition.objects.create(
            tenant=self.tenant_a, step=self.recv_step, label="Bore", type="NUMERIC",
            nominal=10.0, upper_tol=0.05, lower_tol=0.05)
        report = self._report(3, 0, 1, acceptability_constant_k=Decimal("1.0"),
                              variables_characteristic=bore)
        ncr = raise_ncr(tenant=self.tenant_a, description="Bore", reports=[report])
        QualityReports.objects.filter(pk=report.pk).update(status="FAIL")
        report.refresh_from_db()
        for sn, v in ((1, 10.0), (2, 10.01), (3, 9.99)):
            MeasurementResult.objects.create(tenant=self.tenant_a, report=report, definition=bore,
                                             value_numeric=v, sample_number=sn, created_by=self.user_a)
        ri.evaluate_lot_acceptance(report)
        ncr.refresh_from_db()
        self.assertEqual((report.status, ncr.state), ("PASS", "CLOSED"))


# --- Q4: one reading doesn't decide a lot ---------------------------------------------------

class RecordInspectionFollowsThePlanTests(_R):

    def test_one_reading_doesnt_pass_a_sample_of_two(self):
        report = self._report(2, 0, 1)
        ri.record_inspection(report, [{"definition": self.char.id, "value_pass_fail": "PASS"}],
                             self.user_a)
        report.refresh_from_db()
        self.assertEqual(report.status, "PENDING")
        ri.record_inspection(report, [{"definition": self.char.id, "value_pass_fail": "PASS"}],
                             self.user_a)
        report.refresh_from_db()
        self.assertEqual(report.status, "PASS")


# --- Q5: deleted substeps don't park a QA-gated step -----------------------------------------

class DeletedSubstepsSignoffTests(QaStepSignoffTests):

    def test_a_step_whose_substeps_were_all_deleted_waits_for_sign_off(self):
        from Tracker.models import Substep
        from Tracker.services.qms.step_signoff import pending_signoffs
        Substep.objects.filter(step=self.step_a).update(archived=True)
        self.assertEqual([p["step"] for p in pending_signoffs()], [self.step_a.name])


# --- siblings ------------------------------------------------------------------------------

class SiblingTests(_R):

    def test_a_correction_isnt_a_defective(self):
        from Tracker.models import QualityErrorsList, QualityReportDefect
        report = self._report(2, 0, 1)
        fixed = QualityErrorsList.objects.create(tenant=self.tenant_a, error_name="Burr")
        QualityReportDefect.objects.create(report=report, error_type=fixed, is_correction=True)
        ri.record_sample_units(report, self._units((1, "PASS"), (2, "PASS")), self.user_a)
        report.refresh_from_db()
        self.assertEqual(report.status, "PASS")

    def test_the_dwi_evaluation_counts_as_the_verdict_does(self):
        report = self._report(2, 1, 3)
        ri.record_bulk(report, 2, self.user_a)
        self.authenticate_superuser(self.tenant_a)
        resp = self.client.get(f"/api/MaterialLots/{report.material_lot_id}/evaluate_receiving/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["defectives"], resp.json()["units_recorded"]), (2, 2))

    def test_the_plan_reports_the_severity_it_used(self):
        from Tracker.services.qms.acceptance_sampling import compute_sample_plan
        for strategy in ("C0", "Z19"):
            with self.subTest(strategy=strategy):
                self.assertEqual(compute_sample_plan(lot_size=100, aql=1.0, severity="bogus",
                                                     strategy=strategy).severity, "NORMAL")
