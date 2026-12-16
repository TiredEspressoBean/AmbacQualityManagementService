"""Quality hunt part 1, round 2 — 2026-12-10 (batch 31). Each test failed on the code
before its fix.

M1: a failure is decided when the disposition LINKED to its report is decided — two
FAILs on one visit share one disposition, the later one joined to it, and matching by
creation time read the joined one as never dispositioned. M2: a quality gate counts a
report's defectives by the verdict's own rule. M3: a part that reached MRB on its way
into rework, decided use as is, carries on — it isn't still "rework needed".
"""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from Tracker.models import (
    PartsStatus, QualityReports, QuarantineDisposition, StepExecution, Steps,
)
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_sampling import DecisionPointTestCase
from Tracker.tests.test_visit_cap import RepeatFailureReachesMrbTests


# --- M1: decided by link, not by time ------------------------------------------------------

class TwoFailuresOneDispositionTests(DecisionPointTestCase):

    def _two_failures_decided_use_as_is(self):
        from Tracker.services.qms.disposition import decide_disposition
        first = QualityReports.objects.create(part=self.part, step=self.decision_step,
                                              detected_by=self.user, status='FAIL')
        second = QualityReports.objects.create(part=self.part, step=self.decision_step,
                                               detected_by=self.user, status='FAIL')
        # The second failure was found later on the same visit, and joined the first's
        # disposition (open_disposition_for_failed_report).
        QualityReports.objects.filter(pk=second.pk).update(
            created_at=timezone.now() + timedelta(minutes=5))
        [d] = QuarantineDisposition.objects.filter(part=self.part)
        self.assertEqual(set(d.quality_reports.values_list('pk', flat=True)), {first.pk, second.pk})
        decide_disposition(d, disposition_type='USE_AS_IS', authorized_by=self.user,
                           customer_approval={'reference': 'DC-M1', 'received': True})
        self.part.refresh_from_db()

    def test_a_decided_failure_routes_down_the_pass_path(self):
        self._two_failures_decided_use_as_is()
        self.part.increment_step(operator=self.user)
        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.pass_step)

    def test_a_decided_failure_doesnt_hold_the_release(self):
        from Tracker.services.mes.gates import GateCode, release_blockers
        Steps.objects.filter(pk=self.decision_step.pk).update(sampling_required=True)
        self.decision_step.refresh_from_db()
        type(self.part).objects.filter(pk=self.part.pk).update(requires_sampling=True)
        self._two_failures_decided_use_as_is()
        blockers = release_blockers(self.decision_step, None, self.part.work_order, part=self.part)
        self.assertNotIn(GateCode.SAMPLING_FAILED, {b.code for b in blockers},
                         [b.message for b in blockers])


# --- M2: a gate counts defectives as the verdict does ---------------------------------------

class GateDefectiveCountTests(TenantTestCase):

    def test_an_inspectors_fail_counts_one(self):
        from Tracker.models import MeasurementDefinition, MeasurementResult, PartTypes, Parts
        from Tracker.services.qms.quality_gate import _report_defective_count
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Check")
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id="P-M2", part_type=pt, step=step)
        report = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=step,
                                               status='PENDING', detected_by=self.user_a)
        defn = MeasurementDefinition.objects.create(tenant=self.tenant_a, step=step, label="OD",
                                                    type="NUMERIC", nominal=10, upper_tol=1, lower_tol=1)
        MeasurementResult.objects.create(tenant=self.tenant_a, report=report, definition=defn,
                                         value_numeric=10.0, created_by=self.user_a)
        QualityReports.objects.filter(pk=report.pk).update(status='FAIL')   # the inspector's verdict
        report.refresh_from_db()
        self.assertEqual(_report_defective_count(report), 1)

    def test_a_receiving_report_counts_its_lot_tally(self):
        from Tracker.services.qms.quality_gate import _report_defective_count
        from Tracker.tests.test_receiving_inspection import _ReceivingFixtureMixin

        class _F(_ReceivingFixtureMixin):
            pass
        f = _F()
        f.tenant_a, f.user_a = self.tenant_a, self.user_a
        f._build_fixtures()
        lot = f._make_lot(status="AWAITING_INSPECTION")
        report = QualityReports.objects.create(tenant=self.tenant_a, material_lot=lot,
                                               step=f.recv_step, status='FAIL', sample_size=5,
                                               accept_number=1, reject_number=2, defectives_found=3)
        from Tracker.models import MeasurementResult
        MeasurementResult.objects.create(tenant=self.tenant_a, report=report, definition=f.char,
                                         value_pass_fail="PASS", sample_number=1,
                                         created_by=self.user_a)
        self.assertEqual(_report_defective_count(report), 3)


# --- plausible: an old visit's voided report; a gate hold on a passed lot-mate --------------

class _AtAStep(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.models import PartTypes, Processes, ProcessStep, WorkOrder, WorkOrderStatus
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
        self.step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Check")
        process = Processes.objects.create(tenant=self.tenant_a, name="P", part_type=pt)
        ProcessStep.objects.create(process=process, step=self.step, order=1)
        self.wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-P", quantity=3,
                                           process=process, workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.pt = pt

    def _part(self, sn, status):
        from Tracker.models import Parts
        return Parts.objects.create(tenant=self.tenant_a, ERP_id=sn, part_type=self.pt,
                                    work_order=self.wo, step=self.step, part_status=status)


class OldVisitVoidTests(_AtAStep):

    def test_a_report_voided_on_an_earlier_visit_isnt_awaiting_recapture(self):
        from Tracker.services.qms.report_supersede import awaiting_recapture
        part = self._part("P-V", PartsStatus.QUARANTINED)
        earlier = timezone.now() - timedelta(days=2)
        first = StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                             visit_number=1, status="COMPLETED",
                                             exited_at=earlier + timedelta(hours=1))
        StepExecution.objects.filter(pk=first.pk).update(entered_at=earlier)
        QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                      step_execution=first, status='FAIL', detected_by=self.user_a,
                                      superseded_at=earlier + timedelta(minutes=30))
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                     visit_number=2, status="PENDING")
        self.assertFalse(awaiting_recapture(part))


class GateHoldsTheWholeLotTests(_AtAStep):

    def test_a_passed_lot_mate_waiting_at_the_step_is_held(self):
        from types import SimpleNamespace
        from Tracker.services.qms.quality_gate import _hold
        waiting = self._part("P-READY", PartsStatus.READY_FOR_NEXT_STEP)
        working = self._part("P-WORK", PartsStatus.IN_PROGRESS)
        done = self._part("P-DONE", PartsStatus.COMPLETED)
        _hold(SimpleNamespace(step=self.step), work_order=self.wo, material_lot=None)
        for p in (waiting, working, done):
            p.refresh_from_db()
        self.assertEqual([p.part_status for p in (waiting, working, done)],
                         [PartsStatus.QUARANTINED, PartsStatus.QUARANTINED, PartsStatus.COMPLETED])


# --- M3: use as is after the rework cap carries on ------------------------------------------

class ReworkCapUseAsIsTests(RepeatFailureReachesMrbTests):

    def test_use_as_is_at_mrb_on_the_way_into_rework_carries_on(self):
        from Tracker.services.qms.disposition import decide_disposition
        from Tracker.services.qms.disposition import route_after_decision
        # The Rework step's cap is used up: the next rework decision escalates to MRB.
        Steps.objects.filter(pk=self.rework.pk).update(max_visits=1)
        StepExecution.objects.create(tenant=self.tenant, part=self.part, step=self.rework,
                                     visit_number=1, status="COMPLETED", exited_at=timezone.now())
        self._fail_and_rework()
        self.assertEqual(self.part.step, self.mrb)
        d = QuarantineDisposition.objects.get(part=self.part, current_state="OPEN",
                                              escalated_from_step__isnull=False)
        decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user,
                           customer_approval={"reference": "CONC-M3"})
        route_after_decision(d, self.user)
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, PartsStatus.IN_PROGRESS)
