"""Quality hunt part 2, 2026-12-09 (batch 21). Each test failed on the code before its
fix.

User rulings: one lifecycle for supplier qualifications and part approvals (taking a
source off the approved list holds its undecided dock lots; re-granting releases them;
customer-owned lots exempt); the receiving page shares the DWI capture (one way to
record a reading; a unit is inspected only with every characteristic recorded).
"""
import datetime
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.utils import timezone

from Tracker.models import (
    Companies, MaterialLot, MeasurementDefinition, MeasurementResult, QualityReports,
    StepMeasurementRequirement,
)
from Tracker.services.qms import receiving_inspection
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_receiving_inspection import _ReceivingFixtureMixin


class _R(_ReceivingFixtureMixin, TenantTestCase):

    def setUp(self):
        super().setUp()
        self._build_fixtures()

    def _report(self, n, ac, re, **kw):
        lot = self._make_lot(status="AWAITING_INSPECTION", qty=str(100 + n + ac))
        return QualityReports.objects.create(
            tenant=self.tenant_a, material_lot=lot, step=self.recv_step, status="PENDING",
            sample_size=n, accept_number=ac, reject_number=re, **kw)

    def _reading(self, report, sn, verdict="PASS", definition=None):
        return MeasurementResult.objects.create(
            tenant=self.tenant_a, report=report, definition=definition or self.char,
            value_pass_fail=verdict, sample_number=sn, created_by=self.user_a)


# --- Q1 ------------------------------------------------------------------------------------

class LotDefectiveCountTests(_R):

    def test_switching_counts_the_tally_as_the_verdict_does(self):
        # Reduced plan with a gap (Ac 1, Re 3): readings all in spec, the review's tally
        # says 2 defectives — the verdict accepts in the gap (G), switching saw 0 (A).
        from Tracker.services.qms.severity_switching import classify_lot
        report = self._report(2, 1, 3, defectives_found=2)
        self._reading(report, 1)
        self._reading(report, 2)
        self.assertEqual(classify_lot(report), "G")


# --- Q2 / Q3 (shared capture) ---------------------------------------------------------------

class SharedCaptureTests(_R):

    def _units(self, *pairs, definition=None):
        d = str((definition or self.char).id)
        return [{"sample_number": sn, "measurements": [{"definition": d, "value_pass_fail": v}]}
                for sn, v in pairs]

    def test_a_resubmitted_unit_is_corrected_not_duplicated(self):
        report = self._report(2, 0, 1)
        receiving_inspection.record_sample_units(report, self._units((1, "FAIL"), (2, "PASS")), self.user_a)
        receiving_inspection.record_sample_units(report, self._units((1, "PASS"), (2, "PASS")), self.user_a)
        self.assertEqual(report.measurements.filter(sample_number=1).count(), 1)
        report.refresh_from_db()
        self.assertEqual(report.status, "PASS",
                         (receiving_inspection.lot_tally(report), report.defects.count(),
                          list(report.measurements.values_list('sample_number', 'value_pass_fail', 'is_within_spec'))))

    def test_variables_counts_each_unit_once(self):
        report = self._report(3, 0, 1, acceptability_constant_k=Decimal("1.0"),
                              variables_characteristic=self._numeric())
        for sn, v in ((1, 10.0), (1, 10.0), (2, 10.01)):
            MeasurementResult.objects.create(tenant=self.tenant_a, report=report,
                                             definition=report.variables_characteristic,
                                             value_numeric=v, sample_number=sn, created_by=self.user_a)
        receiving_inspection.evaluate_lot_acceptance(report)
        report.refresh_from_db()
        self.assertEqual(report.status, "PENDING")   # 2 units of 3, not 3 readings

    def test_a_half_measured_unit_isnt_inspected(self):
        second = MeasurementDefinition.objects.create(
            tenant=self.tenant_a, step=self.recv_step, label="Thread", type="PASS_FAIL")
        StepMeasurementRequirement.objects.get_or_create(step=self.recv_step, measurement=second)
        report = self._report(2, 0, 1)
        receiving_inspection.record_sample_units(report, self._units((1, "PASS"), (2, "PASS")), self.user_a)
        report.refresh_from_db()
        self.assertEqual(report.status, "PENDING")
        receiving_inspection.record_sample_units(
            report, self._units((1, "PASS"), (2, "PASS"), definition=second), self.user_a)
        report.refresh_from_db()
        self.assertEqual(report.status, "PASS")

    def _numeric(self):
        return MeasurementDefinition.objects.create(
            tenant=self.tenant_a, step=self.recv_step, label="Bore", type="NUMERIC",
            nominal=10.0, upper_tol=0.05, lower_tol=0.05)


# --- lifecycle: Q5, Q6, Q7 -----------------------------------------------------------------

class SourceLifecycleTests(_R):

    def setUp(self):
        super().setUp()
        self.supplier = Companies.objects.create(tenant=self.tenant_a, name="Acme", is_supplier=True)
        self.customer = Companies.objects.create(tenant=self.tenant_a, name="Fleet", is_customer=True)

    def _dock_lot(self, number, owner=None):
        return MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number=number, received_date=datetime.date(2026, 1, 1),
            received_by=self.user_a, quantity=Decimal(10), quantity_remaining=Decimal(10),
            unit_of_measure="EA", status="AWAITING_INSPECTION", material_type=self.part_type,
            supplier=self.supplier, owner=owner)

    def _held(self, lot):
        from Tracker.services.qms import lot_holds
        lot.refresh_from_db()
        return set(lot_holds.holds(lot))

    def test_a_customer_owned_lot_isnt_held(self):
        self.part_type.requires_supplier_qualification = True
        self.part_type.save(update_fields=["requires_supplier_qualification"])
        theirs = self._dock_lot("L-OWNED", owner=self.customer)
        receiving_inspection.hold_supplier_lots_at_dock(self.supplier)
        self.assertEqual(self._held(theirs), set())

    def test_an_expired_qualification_holds_the_dock(self):
        from Tracker.services.qms import supplier_qualification as sq
        self.part_type.requires_supplier_qualification = True
        self.part_type.save(update_fields=["requires_supplier_qualification"])
        q = sq.open_qualification(supplier=self.supplier, part_type=self.part_type)
        sq.grant(q, user=self.user_a, expiry_date=timezone.localdate() + timedelta(days=10))
        lot = self._dock_lot("L-SQ")
        sq.expire(q)
        self.assertIn(receiving_inspection.HOLD_SUPPLIER_UNQUALIFIED, self._held(lot))

    def test_a_part_approval_suspended_then_granted(self):
        from Tracker.services.qms import part_approval as pa
        self.part_type.requires_part_approval = True
        self.part_type.save(update_fields=["requires_part_approval"])
        a = pa.open_approval(part_type=self.part_type, supplier=self.supplier)
        pa.grant(a, user=self.user_a)
        lot = self._dock_lot("L-PA")
        pa.suspend(a, user=self.user_a, reason="PPAP lapsed")
        self.assertIn(receiving_inspection.HOLD_PART_UNAPPROVED, self._held(lot))
        pa.grant(a, user=self.user_a)
        self.assertNotIn(receiving_inspection.HOLD_PART_UNAPPROVED, self._held(lot))

    def test_a_regrant_needs_a_live_expiry(self):
        from Tracker.services.qms import part_approval as pa
        from Tracker.services.qms import supplier_qualification as sq
        past = timezone.localdate() - timedelta(days=5)
        q = sq.open_qualification(supplier=self.supplier, part_type=self.part_type)
        q.status, q.expiry_date = "EXPIRED", past
        q.save(update_fields=["status", "expiry_date"])
        with self.assertRaisesMessage(ValueError, "set a new expiry"):
            sq.grant(q, user=self.user_a)
        a = pa.open_approval(part_type=self.part_type, supplier=self.supplier)
        a.status, a.expiry_date = "EXPIRED", past
        a.save(update_fields=["status", "expiry_date"])
        with self.assertRaisesMessage(ValueError, "set a new expiry"):
            pa.grant(a, user=self.user_a)


# --- Q4 ------------------------------------------------------------------------------------

class ExpiryReminderKeysTests(_R):

    def test_a_renewed_qualification_is_reminded_again(self):
        from Tracker.services.qms import supplier_qualification as sq
        supplier = Companies.objects.create(tenant=self.tenant_a, name="Beta", is_supplier=True)
        q = sq.open_qualification(supplier=supplier, part_type=self.part_type)
        sq.grant(q, user=self.user_a, expiry_date=timezone.localdate() + timedelta(days=20))
        keys = []
        with mock.patch("Tracker.services.core.notifications.emit",
                        side_effect=lambda *a, **k: keys.append(k.get("idempotency_key"))):
            sq.notify_expiring_soon(q)
            q.expiry_date = timezone.localdate() + timedelta(days=25)   # renewed
            q.save(update_fields=["expiry_date"])
            sq.notify_expiring_soon(q)
        self.assertEqual(len(set(keys)), 2, keys)


# --- Q8 ------------------------------------------------------------------------------------

class SignOffNeedsSomethingPendingTests(TenantTestCase):

    def test_nothing_pending_is_refused(self):
        from Tracker.models import PartTypes, Steps, WorkOrder
        from Tracker.services.mes.step_gates import set_gates_from_flags
        from Tracker.services.qms.step_signoff import sign_off_step
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Shaft")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Final check")
        set_gates_from_flags(step, requires_qa_signoff=True)
        step = Steps.objects.get(pk=step.pk)
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-Q8", quantity=1,
                                      workorder_status="IN_PROGRESS")
        with self.assertRaisesMessage(ValueError, "waiting for a sign-off"):
            sign_off_step(wo, step, self.user_a)


# --- P1 ------------------------------------------------------------------------------------

class RecaptureBySampleTests(TenantTestCase):

    def test_re_capturing_unit_one_supersedes_unit_ones_reading(self):
        from Tracker.models import (
            Parts, PartTypes, StepExecution, StepExecutionMeasurement, Steps, Substep,
            SubstepCompletion, WorkOrder,
        )
        from Tracker.services.qms.inline_capture import record_dwi_measurement
        t = self.tenant_a
        pt = PartTypes.objects.create(tenant=t, name="Pin")
        step = Steps.objects.create(tenant=t, part_type=pt, name="Gauge")
        wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-P1", quantity=1, workorder_status="IN_PROGRESS")
        part = Parts.objects.create(tenant=t, ERP_id="P1-1", part_type=pt, work_order=wo, step=step)
        ex = StepExecution.objects.create(tenant=t, part=part, step=step, visit_number=1,
                                          status="IN_PROGRESS")
        sub = Substep.objects.create(tenant=t, step=step, order=1, title="Measure 3",
                                     is_inspection_point=True)
        d = MeasurementDefinition.objects.create(tenant=t, step=step, label="OD", type="NUMERIC",
                                                 nominal=1.0, upper_tol=0.1, lower_tol=0.1)
        for sn, v in ((1, 1.01), (2, 1.02), (3, 1.03)):
            record_dwi_measurement(step_execution=ex, substep=sub, measurement_definition=d,
                                   value=v, recorded_by=self.user_a, sample_number=sn)
        SubstepCompletion.objects.create(tenant=t, substep=sub, step_execution=ex,
                                         completed_by=self.user_a, is_voided=True)
        record_dwi_measurement(step_execution=ex, substep=sub, measurement_definition=d,
                               value=1.05, recorded_by=self.user_a, sample_number=1)
        current = sorted(float(s.value) for s in StepExecutionMeasurement.objects.filter(
            step_execution=ex, is_current_version=True))
        self.assertEqual(current, [1.02, 1.03, 1.05])


# --- W1 (walk) -----------------------------------------------------------------------------

class ClosedRequestStagesTests(TenantTestCase):

    def test_a_closed_request_has_no_stage_waiting(self):
        from django.contrib.auth import get_user_model
        from Tracker.models import ApprovalTemplate
        from Tracker.services.core.approval import cancel_approval_request, create_approval_from_template
        from Tracker.services.core.approval_stages import describe
        mk = lambda n: get_user_model().objects.create_user(  # noqa: E731
            username=n, email=f"{n}@w1.test", password="x", tenant=self.tenant_a)
        eng, mgr = mk("w1-eng"), mk("w1-mgr")
        t = ApprovalTemplate.objects.create(
            tenant=self.tenant_a, template_name="W1", approval_type="DOCUMENT_RELEASE",
            approval_sequence="SEQUENTIAL", approval_flow_type="ALL_REQUIRED",
            approval_stages=[{"users": [eng.id]}, {"users": [mgr.id]}])
        req = create_approval_from_template(t, t, self.user_a)
        self.assertTrue(describe(req)[0]["open"])
        cancel_approval_request(req)
        req.refresh_from_db()
        stages = describe(req)
        self.assertFalse(any(st["open"] for st in stages))
        self.assertEqual({m["status"] for st in stages for m in st["members"]}, {"NOT_ASKED"})
