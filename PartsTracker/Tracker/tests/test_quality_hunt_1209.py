"""Quality measuring hunt, 2026-12-09 (batch 17). Each test failed on the code before its
fix, or records why a finding was not reproduced.

A.  A released quarantine gives the unit back the status it had (stock, awaiting
    pickup), not IN_PROGRESS — by a hand-raised NCR and by a failed load.
P4. (User ruling) an undone rework decision wins over a later use-as-is on its twin.
B.  A cancelled CAPA's verification can't close or reopen it.
P3. A completed or cancelled CAPA task can't be completed again.
C.  The step-failure notice names the open visit, not the oldest finished one.
D.  A one-sided tolerance shows only the limit that exists.
P1. Voiding a first piece with no part at the step doesn't name the old piece.
P2. (User ruling) QA may close a return-to-customer decision before it ships; the
    dock can still send it back.
P5. The step's quality gate is evaluated on a PASS too.
"""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from django.utils import timezone

from Tracker.models import (
    NCR, Parts, PartsStatus as S, PartTypes, Processes, ProcessStep, QualityReports,
    QuarantineDisposition, StepExecution, Steps, WorkOrder,
)
from Tracker.tests.base import TenantTestCase

APPROVAL = {'reference': 'DC-1209', 'received': True}


class _Q(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.qa = get_user_model().objects.create_user(
            username="qh-qa", email="qa@qh.test", password="x", tenant=t)
        self.pt = PartTypes.objects.create(tenant=t, name="Injector", ID_prefix="INJ")
        self.process = Processes.objects.create(tenant=t, name="Build", part_type=self.pt,
                                                status="APPROVED")
        self.work = self._step("Work", 1)
        self.pack = self._step("Pack", 2)
        self.wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-QH", quantity=3,
                                           workorder_status="IN_PROGRESS", process=self.process)

    def _step(self, name, order, **kw):
        s = Steps.objects.create(tenant=self.tenant_a, part_type=self.pt, name=name, **kw)
        ProcessStep.objects.create(process=self.process, step=s, order=order)
        return s

    def _part(self, erp, step=None, status=S.IN_PROGRESS):
        return Parts.objects.create(tenant=self.tenant_a, ERP_id=erp, part_type=self.pt,
                                    work_order=self.wo, step=step or self.work, part_status=status)

    def _contain(self, ncr):
        NCR.objects.filter(pk=ncr.pk).update(
            containment_action="Held at the dock.", containment_completed_at=timezone.now(),
            containment_completed_by=self.qa)

    def _status(self, part):
        return Parts.objects.get(pk=part.pk).part_status


# --- A and P4 --------------------------------------------------------------------------------

class ReleasedQuarantineRestoresStatusTests(_Q):

    def _raise(self, parts):
        from Tracker.services.qms.ncr import raise_ncr_for_parts
        return raise_ncr_for_parts(parts, description="Wrong torque on the clamp", user=self.user_a)

    def test_a_stocked_unit_used_as_is_goes_back_to_stock(self):
        from Tracker.services.qms.ncr import decide_ncr
        p = self._part("A-1", self.pack, S.IN_STOCK)
        ncr = self._raise([p])
        self.assertEqual(self._status(p), S.QUARANTINED)
        decide_ncr(ncr, disposition_type="USE_AS_IS", authorized_by=self.qa,
                   customer_approval=APPROVAL)
        self.assertEqual(self._status(p), S.IN_STOCK)

    def test_awaiting_pickup_not_a_nonconformance_goes_back(self):
        from Tracker.services.qms.ncr import decide_ncr
        p = self._part("A-2", self.pack, S.AWAITING_PICKUP)
        ncr = self._raise([p])
        # Withdrawing a finding: its report voided and captured again with a PASS (the
        # product's rule).
        again = QualityReports.objects.create(tenant=self.tenant_a, part=p, step=self.pack,
                                              status="PASS", detected_by=self.user_a)
        QualityReports.objects.filter(part=p, status="FAIL").update(
            superseded_at=timezone.now(), replaced_by=again)
        decide_ncr(ncr, disposition_type="NOT_NONCONFORMANCE", authorized_by=self.qa)
        self.assertEqual(self._status(p), S.AWAITING_PICKUP)

    def test_a_failed_load_gives_each_member_back_its_own_status(self):
        from Tracker.models import BatchExecution
        from Tracker.services.qms.ncr import decide_ncr
        working = self._part("A-3", self.work, S.IN_PROGRESS)
        stocked = self._part("A-4", self.work, S.IN_STOCK)
        batch = BatchExecution.objects.create(tenant=self.tenant_a, work_order=self.wo,
                                              step=self.work, started_by=self.user_a)
        batch.parts.set([working, stocked])
        QualityReports.objects.create(tenant=self.tenant_a, batch_execution=batch, step=self.work,
                                      status="FAIL", description="cycle fail",
                                      detected_by=self.user_a)
        self.assertEqual((self._status(working), self._status(stocked)),
                         (S.QUARANTINED, S.QUARANTINED))
        ncr = NCR.objects.get(batch_execution=batch)
        decide_ncr(ncr, disposition_type="USE_AS_IS", authorized_by=self.qa,
                   customer_approval=APPROVAL)
        self.assertEqual((self._status(working), self._status(stocked)),
                         (S.IN_PROGRESS, S.IN_STOCK))

    def test_rework_on_one_twin_wins_over_use_as_is_on_the_other(self):
        # P4 with A: a stocked unit on two NCRs; rework decided first (deferred while
        # the twin was undecided), then use as is on the twin.
        from Tracker.services.qms.ncr import decide_ncr
        p = self._part("A-5", self.pack, S.IN_STOCK)
        first = self._raise([p])
        second = self._raise([p])
        decide_ncr(first, disposition_type="REWORK", authorized_by=self.qa)
        self.assertEqual(self._status(p), S.QUARANTINED)
        decide_ncr(second, disposition_type="USE_AS_IS", authorized_by=self.qa,
                   customer_approval=APPROVAL)
        self.assertEqual(self._status(p), S.REWORK_NEEDED)


class OneWayIntoQuarantineLintTests(SimpleTestCase):
    """A: a part is quarantined through part_status.quarantine, which keeps the status
    it had. A hand-written `part.part_status = ...QUARANTINED` loses it."""

    def test_no_hand_written_quarantine(self):
        import os
        import re
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        pattern = re.compile(r"\.part_status\s*=\s*(PartsStatus|S)\.QUARANTINED\b")
        found, scanned = [], 0
        for top in ("services", "viewsets", "serializers", "models"):
            for dirpath, _, files in os.walk(os.path.join(root, top)):
                if '__pycache__' in dirpath:
                    continue
                for fn in files:
                    if not fn.endswith('.py'):
                        continue
                    path = os.path.join(dirpath, fn)
                    rel = os.path.relpath(path, root).replace(os.sep, '/')
                    scanned += 1
                    if rel == 'services/mes/part_status.py':
                        continue
                    for n, line in enumerate(open(path, encoding='utf-8'), start=1):
                        if pattern.search(line):
                            found.append(f"{rel}:{n}")
        self.assertGreater(scanned, 50, "the lint scanned almost nothing — check the walk")
        self.assertFalse(found, "Quarantine through services/mes/part_status.quarantine:\n  "
                                + "\n  ".join(found))


# --- B and P3 --------------------------------------------------------------------------------

class _Capa(_Q):

    def setUp(self):
        super().setUp()
        from Tracker.models import CAPA, CapaSeverity, CapaStatus, CapaType, RcaRecord
        self.capa = CAPA.objects.create(
            tenant=self.tenant_a, capa_number="CAPA-QH-1", problem_statement="scoring",
            capa_type=CapaType.CORRECTIVE, severity=CapaSeverity.MAJOR,
            initiated_by=self.user_a, assigned_to=self.user_a, status=CapaStatus.IN_PROGRESS)
        RcaRecord.objects.create(
            tenant=self.tenant_a, capa=self.capa, rca_method='FIVE_WHYS',
            problem_description='scoring', root_cause_summary='Worn tooling',
            root_cause_verification_status='VERIFIED')


class CancelledCapaVerificationTests(_Capa):

    def test_a_cancelled_capa_isnt_closed_or_reopened(self):
        from Tracker.models import CapaStatus, CapaVerification
        from Tracker.services.qms.capa import verify_capa_effectiveness
        v = CapaVerification.objects.create(tenant=self.tenant_a, capa=self.capa,
                                            verification_method="Monitor", verification_criteria="0")
        type(self.capa).objects.filter(pk=self.capa.pk).update(status=CapaStatus.CANCELLED)
        for confirmed in (True, False):
            v.refresh_from_db()
            with self.assertRaisesMessage(ValidationError, "cancelled"):
                verify_capa_effectiveness(v, self.qa, confirmed=confirmed, notes="checked")
        self.capa.refresh_from_db()
        self.assertEqual(self.capa.status, CapaStatus.CANCELLED)


class CapaTaskCompletedOnceTests(_Capa):

    def _task(self, status):
        from Tracker.models import CapaTasks
        return CapaTasks.objects.create(tenant=self.tenant_a, capa=self.capa,
                                        task_number=f"CAPA-QH-1-T{status[:2]}",
                                        task_type="CORRECTIVE", description="Replace the tool",
                                        assigned_to=self.user_a, status=status)

    def test_a_completed_task_isnt_completed_again(self):
        from Tracker.services.qms.capa import complete_capa_task
        task = self._task("COMPLETED")
        with self.assertRaisesMessage(ValueError, "already completed"):
            complete_capa_task(task, self.qa, notes="again")

    def test_a_cancelled_task_isnt_completed(self):
        from Tracker.services.qms.capa import complete_capa_task
        task = self._task("CANCELLED")
        with self.assertRaisesMessage(ValueError, "cancelled"):
            complete_capa_task(task, self.qa, notes="anyway")


# --- C ---------------------------------------------------------------------------------------

class StepFailureNamesTheOpenVisitTests(_Q):

    def test_the_open_visit_on_a_repeat(self):
        from datetime import timedelta
        from Tracker.services.qms.quality_report import _notify_step_failure
        p = self._part("C-1")
        now = timezone.now()
        old = StepExecution.objects.create(tenant=self.tenant_a, part=p, step=self.work,
                                           visit_number=1, status="COMPLETED")
        StepExecution.objects.filter(pk=old.pk).update(entered_at=now - timedelta(hours=2),
                                                       exited_at=now - timedelta(hours=1))
        live = StepExecution.objects.create(tenant=self.tenant_a, part=p, step=self.work,
                                            visit_number=2, status="IN_PROGRESS")
        report = QualityReports.objects.create(tenant=self.tenant_a, part=p, step=self.work,
                                               status="PASS", detected_by=self.user_a)
        with mock.patch("Tracker.services.core.notifications.emit") as emit:
            _notify_step_failure(report)
        payload = emit.call_args.args[1] if len(emit.call_args.args) > 1 else emit.call_args.kwargs.get('payload')
        self.assertEqual(str(payload.step_execution_id), str(live.pk))


# --- D ---------------------------------------------------------------------------------------

class OneSidedToleranceTests(_Q):

    def _text(self, lower_tol, upper_tol):
        from Tracker.models import MeasurementDefinition, MeasurementResult
        from Tracker.services.qms.ncr import _reading_text
        d = MeasurementDefinition.objects.create(
            tenant=self.tenant_a, step=self.work, label="Bore", type="NUMERIC", unit="mm",
            nominal=Decimal("4.000"), lower_tol=lower_tol, upper_tol=upper_tol)
        p = self._part(f"D-{lower_tol}-{upper_tol}")
        r = QualityReports.objects.create(tenant=self.tenant_a, part=p, step=self.work,
                                          status="PASS", detected_by=self.user_a)
        m = MeasurementResult.objects.create(tenant=self.tenant_a, report=r, definition=d,
                                             value_numeric=Decimal("4.007"), is_within_spec=False,
                                             created_by=self.user_a)
        return _reading_text(m)

    def test_only_an_upper_limit(self):
        text = self._text(None, Decimal("0.005"))
        self.assertNotIn("4–", text)
        self.assertIn("max 4.005", text)

    def test_only_a_lower_limit(self):
        text = self._text(Decimal("0.005"), None)
        self.assertIn("min 3.995", text)

    def test_both(self):
        self.assertIn("limits 3.995–4.005", self._text(Decimal("0.005"), Decimal("0.005")))


# --- P1 --------------------------------------------------------------------------------------

class VoidedFirstPieceWithNoPartHereTests(_Q):

    def test_failing_the_re_inspection_doesnt_hold_the_piece_that_left(self):
        from Tracker.models import FPIRecord, FPIStatus
        from Tracker.services.mes.step_gates import set_gates_from_flags
        from Tracker.services.qms.fpi import fail_fpi, void_fpi_pass
        set_gates_from_flags(self.work, requires_first_piece_inspection=True)
        self.work.refresh_from_db()
        left = self._part("P1-1", self.pack)
        fpi = FPIRecord.objects.create(
            tenant=self.tenant_a, work_order=self.wo, step=self.work, part_type=self.pt,
            designated_part=left, status=FPIStatus.PASSED, result="PASS",
            inspected_by=self.user_a, inspected_at=timezone.now())
        fresh = void_fpi_pass(fpi, self.qa, "Read on the wrong gauge")
        self.assertNotEqual(fresh.designated_part_id, left.pk)
        try:
            fail_fpi(fresh, self.qa, notes="out")
        except ValueError:
            pass   # no first piece made yet: refusing is fine
        self.assertEqual(self._status(left), S.IN_PROGRESS)
        self.assertFalse(QualityReports.objects.filter(part=left, status="FAIL").exists())


# --- P2 --------------------------------------------------------------------------------------

class ReturnClosedBeforeShippingTests(_Q):

    def test_the_dock_still_sends_it_back_and_the_undo_works(self):
        from Tracker.models import Companies, CustomerShipment, Orders
        from Tracker.services.qms.customer_return import (
            receive_return, return_unrepaired, undo_return_unrepaired,
        )
        from Tracker.services.qms.disposition import decide_disposition
        from Tracker.services.qms.ncr import close_decided
        t = self.tenant_a
        customer = Companies.objects.create(tenant=t, name="Fleet", is_customer=True)
        order = Orders.objects.create(tenant=t, name="ORD-P2", company=customer,
                                      order_status="COMPLETED")
        WorkOrder.objects.filter(pk=self.wo.pk).update(related_order=order)
        shipped = Parts.objects.create(
            tenant=t, ERP_id="P2-1", part_type=self.pt, work_order=self.wo, order=order,
            part_status=S.SHIPPED,
            customer_shipment=CustomerShipment.objects.create(tenant=t, customer=customer))
        cr = receive_return(shipped, user=self.user_a, process=self.process,
                            complaint="Leaks after 200 h.")
        self._contain(cr.ncr)
        d = QuarantineDisposition.objects.get(part=cr.returned_part, ncr=cr.ncr)
        decide_disposition(d, disposition_type="RETURN_TO_CUSTOMER", authorized_by=self.qa,
                           notes="Customer declined repair.")
        close_decided(NCR.objects.get(pk=cr.ncr_id), self.qa)
        d.refresh_from_db()
        self.assertEqual(d.current_state, "CLOSED")
        return_unrepaired(cr, user=self.user_a, carrier="UPS")
        back = Parts.objects.get(pk=cr.returned_part_id)
        self.assertEqual(back.part_status, S.RMA_CLOSED)
        # The void's undo (its caller saves the part): back to held, the decision open
        # again so it can be sent back for real.
        self.assertEqual(undo_return_unrepaired(back, user=self.qa, reason="Didn't go"),
                         S.QUARANTINED)
        d.refresh_from_db()
        self.assertEqual(d.current_state, "IN_PROGRESS")


# --- P5 --------------------------------------------------------------------------------------

class GateEvaluatedOnPassTests(_Q):

    def test_a_fail_rate_reached_on_a_pass_fires(self):
        from Tracker.models import SamplingRuleSet, StepGateFiring
        from Tracker.services.qms.quality_report import record_quality_report_side_effects
        SamplingRuleSet.objects.create(
            tenant=self.tenant_a, part_type=self.pt, process=self.process, step=self.work,
            name="gate", active=True, gate_metric="FAIL_RATE_PCT", gate_threshold=Decimal("20"),
            gate_min_sample=10)
        WorkOrder.objects.filter(pk=self.wo.pk).update(quantity=10)
        parts = [self._part(f"P5-{i}") for i in range(10)]
        for p in parts[:2]:
            QualityReports.objects.create(tenant=self.tenant_a, part=p, step=self.work,
                                          status="FAIL", detected_by=self.user_a)
        for p in parts[2:]:
            r = QualityReports.objects.create(tenant=self.tenant_a, part=p, step=self.work,
                                              status="PASS", detected_by=self.user_a)
            record_quality_report_side_effects(r)
        self.assertTrue(StepGateFiring.objects.filter(step=self.work, work_order=self.wo).exists())
