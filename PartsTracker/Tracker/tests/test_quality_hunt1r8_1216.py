"""Quality hunt part 1, round 8 (the closing round) — 2026-12-16 (batch 50). Each test
failed on the code before its change (batch 49's, 2ef23b1c)."""
from django.utils import timezone

from Tracker.models import NCR, Parts, PartsStatus, QualityReports, QuarantineDisposition, StepExecution
from Tracker.tests.base import make_disposition
from Tracker.tests import (test_customer_return as returns, test_disposition_rework_routing as routing)
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep


# --- 1, 3: a second loop at the rework step; carried round = left it --------------------------

class SecondLoopTests(routing.DispositionReworkRoutingTests):

    def _second_loop_done(self):
        """A first rework routed to R; its re-inspection at R fails and a second rework is
        decided there (Major NCR, no containment); the rework is done and the part leaves R."""
        from Tracker.services.mes.parts import _close_open_rework_disposition
        from Tracker.services.qms.disposition import route_after_decision
        first = self._rework_disposition()
        route_after_decision(first, self.user)
        Parts.objects.filter(pk=self.part.pk).update(part_status=PartsStatus.QUARANTINED)
        second = make_disposition(tenant=self.tenant, part=self.part, step=self.rework_step,
                                  disposition_type="REWORK", severity="MAJOR", description="again")
        route_after_decision(second, self.user)
        StepExecution.objects.filter(part=self.part, step=self.rework_step, exited_at__isnull=True).update(
            status="COMPLETED", started_at=timezone.now(), exited_at=timezone.now())
        Parts.objects.filter(pk=self.part.pk).update(step=self.task_step, part_status="IN_PROGRESS")
        self.part.refresh_from_db()
        _close_open_rework_disposition(self.part, self.user)
        second.refresh_from_db()
        self.assertNotEqual(second.current_state, "CLOSED")   # containment missing
        return second

    def test_containment_closes_a_rework_decided_at_its_rework_step(self):            # 1
        from Tracker.services.qms.ncr import record_containment
        second = self._second_loop_done()
        record_containment(second.ncr, action="Lot re-checked", user=self.user)
        second.refresh_from_db()
        self.assertEqual(second.current_state, "CLOSED")

    def test_a_rework_decided_at_its_rework_step_closes_by_hand_once_done(self):      # 1
        from Tracker.services.qms.disposition import complete_disposition_resolution
        second = self._second_loop_done()
        NCR.objects.filter(pk=second.ncr_id).update(containment_action="Lot re-checked",
                                                    containment_completed_at=timezone.now())
        complete_disposition_resolution(QuarantineDisposition.objects.get(pk=second.pk), self.user)
        second.refresh_from_db()
        self.assertEqual(second.current_state, "CLOSED")

    def test_a_twin_use_as_is_doesnt_release_a_part_in_its_rework_loop(self):         # 3
        from Tracker.services.qms.disposition import decide_disposition, route_after_decision
        from Tracker.models import StepTransitionLog
        first = self._rework_disposition()
        route_after_decision(first, self.user)
        # The move into the rework loop, logged as a routing move is: not the loop done.
        StepTransitionLog.objects.create(part=self.part, step=self.rework_step, operator=self.user)
        self.part.refresh_from_db()
        in_loop = (self.part.step_id, self.part.part_status)
        twin = make_disposition(tenant=self.tenant, part=self.part, step=self.rework_step,
                                severity="MINOR", description="cosmetic")
        decide_disposition(twin, disposition_type="USE_AS_IS", authorized_by=self.user,
                           customer_approval={"reference": "C-50"})
        self.part.refresh_from_db()
        self.assertEqual((self.part.step_id, self.part.part_status), in_loop)


# --- 2: return to customer is an ending -------------------------------------------------------

class ReturnToCustomerEndsTests(returns._ReturnFixture):

    def test_a_started_rework_doesnt_block_the_return_and_closes_as_moot(self):       # 2a, 2b
        from Tracker.services.qms.customer_return import return_unrepaired
        from Tracker.services.qms.disposition import decide_disposition
        cr = self._receive()
        first = self._decide(cr, "REWORK")                          # rework begun
        part = Parts.objects.get(pk=cr.returned_part_id)
        Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.QUARANTINED)
        second = make_disposition(tenant=self.tenant_a, part=part, step=part.step, ncr=cr.ncr)
        decide_disposition(second, disposition_type="RETURN_TO_CUSTOMER", authorized_by=self.user_a)
        return_unrepaired(cr, user=self.user_a)
        first.refresh_from_db()
        self.assertEqual((first.current_state, first.moot_under_id), ("CLOSED", second.pk))
        self.assertEqual(QuarantineDisposition.objects.get(pk=second.pk).effect["kind"], "ENDED")

    def test_a_decision_on_a_unit_at_the_customer_is_never_corrected(self):           # 2c
        from unittest import mock
        from Tracker.services.qms.disposition import correct_decision, decide_disposition
        d = make_disposition(tenant=self.tenant_a, part=self.shipped, held=False)
        decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "C-50"})        # a record: NO_EFFECT
        with mock.patch.object(self.user_a, "has_tenant_perm", return_value=True):
            with self.assertRaisesMessage(ValueError, "has left"):
                correct_decision(QuarantineDisposition.objects.get(pk=d.pk), disposition_type="REWORK",
                                 user=self.user_a, reason="Should have been reworked")


# --- 4: the gate's hold skips a unit already under a decision --------------------------------

class GateSkipsDecidedUnitTests(_AtAStep):

    def test_a_unit_in_its_rework_isnt_held_and_the_firing_says_why(self):
        from Tracker.models import GateAction, GateMetric, SamplingRuleSet
        from Tracker.services.qms.quality_gate import evaluate_step_gate
        rs = SamplingRuleSet.objects.create(
            tenant=self.tenant_a, part_type=self.pt, step=self.step, name="Gate 50", active=True,
            gate_metric=GateMetric.CONSECUTIVE_FAILS, gate_threshold=1,
            gate_actions=[GateAction.HOLD_LOT])
        bad = self._part("P-50F", PartsStatus.QUARANTINED)
        reworking = self._part("P-50R", PartsStatus.READY_FOR_NEXT_STEP)
        make_disposition(tenant=self.tenant_a, part=reworking, step=self.step, disposition_type="REWORK",
                         decision_authorized_by=self.user_a)
        reworking.refresh_from_db()
        self.assertEqual(reworking.part_status, PartsStatus.REWORK_NEEDED)
        report = QualityReports.objects.create(tenant=self.tenant_a, part=bad, step=self.step,
                                               status="PENDING", detected_by=self.user_a)
        QualityReports.objects.filter(pk=report.pk).update(status="FAIL")  # tenant-safe: fixture
        report.refresh_from_db()
        firing = evaluate_step_gate(ruleset=rs, work_order=self.wo, trigger=report, triggering_part=bad,
                                    user=self.user_a)
        reworking.refresh_from_db()
        self.assertEqual(reworking.part_status, PartsStatus.REWORK_NEEDED)
        firing.refresh_from_db()
        self.assertEqual([s["ERP_id"] for s in firing.hold_skipped], ["P-50R"])
