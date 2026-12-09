"""A decision routes on this visit's evidence; a unit back from rework is inspected
again (batch 16, item 10 — user rulings 2026-12-09). Each test failed on the code before
its fix.

10a. ISO 9001 8.7.1: a unit back from rework is inspected at an inspection step whatever
     the sampling rate — sampling picks first-time units only.
10b. QA_RESULT and MEASUREMENT route on THIS visit's report: tied to it, or untied and
     made since it began. A visit with none waits for one, as a unit with no report
     ever does; never an earlier visit's result.
10d. A voided (archived) or superseded report never routes a unit.
"""
from datetime import timedelta

from django.utils import timezone

from Tracker.models import (
    EdgeType, MeasurementDefinition, MeasurementResult, Parts, PartsStatus, QualityReports,
    SamplingRule, SamplingRuleSet, StepEdge, StepExecution,
)
from Tracker.models.mes_lite import DecisionDataMissing
from Tracker.tests.test_shop_floor_closeout_1209 import AUTH, _Shop


class _Loop(_Shop):
    """Inspect (a decision) → Pack on pass; → Rework on fail; Rework → Inspect."""

    decision_type = "QA_RESULT"

    def setUp(self):
        super().setUp()
        self.inspect = self._step("Inspect", 1, is_decision_point=True,
                                  decision_type=self.decision_type)
        self.pack = self._step("Pack", 2)
        self.rework = self._step("Rework", 3, step_type="REWORK")
        self._edge(self.inspect, self.pack)
        self._edge(self.inspect, self.rework, EdgeType.ALTERNATE)
        self._edge(self.rework, self.inspect)
        self.wo = self._wo(n=1)
        self.t0 = timezone.now() - timedelta(hours=2)

    def _visit(self, part, step, n, *, done=False, at=None):
        at = at or self.t0 + timedelta(minutes=10 * n)
        v = StepExecution.objects.create(tenant=self.tenant, part=part, step=step, visit_number=n,
                                         status="COMPLETED" if done else "IN_PROGRESS",
                                         training_authorization=AUTH)
        StepExecution.objects.filter(pk=v.pk).update(
            entered_at=at, exited_at=(at + timedelta(minutes=5)) if done else None)
        v.refresh_from_db()
        return v

    def _report(self, part, status, visit=None, at=None, **kw):
        r = QualityReports.objects.create(tenant=self.tenant, part=part, step=self.inspect,
                                          status=status, detected_by=self.user,
                                          step_execution=visit, **kw)
        if at is not None:
            QualityReports.objects.filter(pk=r.pk).update(created_at=at)
        return r

    def _unit(self, erp="U-1"):
        return self._part(self.wo, erp, self.inspect, visit=False)


class QaResultRoutesOnThisVisitTests(_Loop):

    slug = "sf16-qa"

    def test_an_old_fail_doesnt_route_a_later_visit(self):
        p = self._unit()
        v1 = self._visit(p, self.inspect, 1, done=True)
        self._report(p, "FAIL", v1)
        self._visit(p, self.inspect, 2)
        with self.assertRaises(DecisionDataMissing):
            Parts.objects.get(pk=p.pk).get_next_step()

    def test_an_old_pass_doesnt_route_a_later_uninspected_visit(self):
        p = self._unit()
        v1 = self._visit(p, self.inspect, 1, done=True)
        self._report(p, "PASS", v1)
        self._visit(p, self.inspect, 2)
        with self.assertRaises(DecisionDataMissing):
            Parts.objects.get(pk=p.pk).get_next_step()

    def test_this_visits_own_report_routes(self):
        p = self._unit()
        v1 = self._visit(p, self.inspect, 1, done=True)
        self._report(p, "FAIL", v1)
        v2 = self._visit(p, self.inspect, 2)
        self._report(p, "PASS", v2)
        self.assertEqual(Parts.objects.get(pk=p.pk).get_next_step(), self.pack)

    # Follow-up ruling 2026-12-09: two live reports on one visit — the WORST wins
    # (FAIL > REPAIR > PENDING > PASS), and PENDING waits.
    def test_a_fail_beside_a_later_pass_routes_to_fail(self):
        p = self._unit()
        v = self._visit(p, self.inspect, 1)
        self._report(p, "FAIL", v, at=timezone.now() - timedelta(minutes=30))
        self._report(p, "PASS", v)
        self.assertEqual(Parts.objects.get(pk=p.pk).get_next_step(), self.rework)

    def test_a_pending_placeholder_waits(self):
        p = self._unit()
        v = self._visit(p, self.inspect, 1)
        self._report(p, "PASS", v, at=timezone.now() - timedelta(minutes=30))
        self._report(p, "PENDING", v)
        with self.assertRaisesMessage(DecisionDataMissing, "still pending"):
            Parts.objects.get(pk=p.pk).get_next_step()

    def test_an_untied_report_made_since_the_visit_began_counts(self):
        p = self._unit()
        self._visit(p, self.inspect, 1)
        self._report(p, "PASS")
        self.assertEqual(Parts.objects.get(pk=p.pk).get_next_step(), self.pack)


class VoidedReportsNeverRouteTests(_Loop):
    """10d: a FAIL voided and replaced by a PASS routes on the PASS, whichever was made
    first; superseded likewise."""

    slug = "sf16-void"

    def test_fail_then_pass_fail_voided(self):
        p = self._unit()
        v = self._visit(p, self.inspect, 1)
        self._report(p, "FAIL", v, archived=True)
        self._report(p, "PASS", v)
        self.assertEqual(Parts.objects.get(pk=p.pk).get_next_step(), self.pack)

    def test_pass_then_a_later_fail_voided(self):
        p = self._unit()
        v = self._visit(p, self.inspect, 1)
        self._report(p, "PASS", v, at=timezone.now() - timedelta(minutes=30))
        self._report(p, "FAIL", v, archived=True)
        self.assertEqual(Parts.objects.get(pk=p.pk).get_next_step(), self.pack)

    def test_pass_then_a_later_fail_superseded(self):
        p = self._unit()
        v = self._visit(p, self.inspect, 1)
        self._report(p, "PASS", v, at=timezone.now() - timedelta(minutes=30))
        self._report(p, "FAIL", v, superseded_at=timezone.now())
        self.assertEqual(Parts.objects.get(pk=p.pk).get_next_step(), self.pack)


class MeasurementRoutesOnThisVisitTests(_Loop):

    slug = "sf16-meas"
    decision_type = "MEASUREMENT"

    def setUp(self):
        super().setUp()
        StepEdge.objects.filter(from_step=self.inspect).delete()
        self.bore = MeasurementDefinition.objects.create(
            tenant=self.tenant, step=self.inspect, label="Bore ID", type="NUMERIC", unit="mm",
            nominal=10.0, upper_tol=10.05, lower_tol=9.95)
        for to, kind in ((self.pack, EdgeType.DEFAULT), (self.rework, EdgeType.ALTERNATE)):
            StepEdge.objects.create(process=self.process, from_step=self.inspect, to_step=to,
                                    edge_type=kind, condition_measurement=self.bore,
                                    condition_operator='lte', condition_value=10.05)

    def _reading(self, part, value, visit):
        r = self._report(part, "PASS", visit)
        MeasurementResult.objects.create(tenant=self.tenant, report=r, definition=self.bore,
                                         value_numeric=value, is_within_spec=value <= 10.05,
                                         created_by=self.user)

    def test_an_old_reading_doesnt_route_a_later_visit(self):
        p = self._unit()
        v1 = self._visit(p, self.inspect, 1, done=True)
        self._reading(p, 10.01, v1)
        self._visit(p, self.inspect, 2)
        with self.assertRaises(DecisionDataMissing):
            Parts.objects.get(pk=p.pk).get_next_step()

    def test_this_visits_reading_routes(self):
        p = self._unit()
        v1 = self._visit(p, self.inspect, 1, done=True)
        self._reading(p, 10.40, v1)
        v2 = self._visit(p, self.inspect, 2)
        self._reading(p, 10.01, v2)
        self.assertEqual(Parts.objects.get(pk=p.pk).get_next_step(), self.pack)


class BypassStatesTheOutcomeTests(_Loop):
    """10c (user ruling): a bypass of the inspection gate at a decision step states the
    route — pass or fail — or the unit waits for inspection. Never an old result."""

    slug = "sf16-bypass"

    def _bypassed(self, outcome=None):
        from django.contrib.auth import get_user_model
        from Tracker.models import StepOverride
        from Tracker.services.mes.step_override import approve_step_override
        self.inspect.sampling_required = True
        self.inspect.save(update_fields=["sampling_required"])
        p = self._unit()
        Parts.objects.filter(pk=p.pk).update(requires_sampling=True)
        v1 = self._visit(p, self.inspect, 1, done=True)
        self._report(p, "PASS", v1)
        v2 = self._visit(p, self.inspect, 2)
        asker = get_user_model().objects.create_user(
            username="sf16-op", email="op@x.test", password="x", tenant=self.tenant)
        o = StepOverride.objects.create(tenant=self.tenant, step_execution=v2,
                                        block_type="SAMPLING_REQUIRED", requested_by=asker,
                                        reason="gauge down")
        approve_step_override(o, self.user, decision_outcome=outcome)
        o.refresh_from_db()
        return Parts.objects.get(pk=p.pk), o

    # Approving re-runs the lot engine, so the visit has been routed — or waits — by now.
    # (Pack and Rework carry no work, so the cascade walks on past them: the route is
    # read off the visit the bypass was on.)
    def test_the_approver_chooses_fail(self):
        _, o = self._bypassed("FAIL")
        self.assertEqual(o.decision_outcome, "FAIL")
        o.step_execution.refresh_from_db()
        self.assertEqual(o.step_execution.next_step, self.rework)

    def test_the_approver_chooses_pass(self):
        _, o = self._bypassed("PASS")
        o.step_execution.refresh_from_db()
        self.assertEqual(o.step_execution.next_step, self.pack)

    def test_no_outcome_waits_for_inspection(self):
        # Visit 1's PASS doesn't route visit 2.
        p, _ = self._bypassed()
        self.assertEqual(p.step, self.inspect)
        with self.assertRaises(DecisionDataMissing):
            p.get_next_step()

    def test_an_outcome_off_a_decision_step_is_refused(self):
        from django.contrib.auth import get_user_model
        from Tracker.models import StepOverride
        from Tracker.services.mes.step_override import approve_step_override
        p = self._part(self.wo, "U-PLAIN", self.pack, visit=False)
        v = self._visit(p, self.pack, 1)
        asker = get_user_model().objects.create_user(
            username="sf16-op2", email="op2@x.test", password="x", tenant=self.tenant)
        o = StepOverride.objects.create(tenant=self.tenant, step_execution=v,
                                        block_type="SAMPLING_REQUIRED", requested_by=asker,
                                        reason="x")
        with self.assertRaisesMessage(ValueError, "isn't a decision"):
            approve_step_override(o, self.user, decision_outcome="PASS")


class BackFromReworkIsInspectedTests(_Loop):
    """10a: a sampled inspection step that never picks this unit still inspects it when
    it comes back from rework; and with 10b, the fresh report routes it on."""

    slug = "sf16-reinspect"

    def setUp(self):
        super().setUp()
        self.inspect.sampling_required = True
        self.inspect.save(update_fields=["sampling_required"])
        rs = SamplingRuleSet.objects.create(tenant=self.tenant, part_type=self.pt,
                                            process=self.process, step=self.inspect,
                                            name="1 in 1000", active=True)
        SamplingRule.objects.create(tenant=self.tenant, ruleset=rs, rule_type="EVERY_NTH_PART",
                                    value=1000, order=1)

    def _arrive_from(self, p, step):
        from Tracker.services.mes.parts import advance_part_step
        Parts.objects.filter(pk=p.pk).update(step=step)
        self._visit(p, step, 1, at=timezone.now() - timedelta(minutes=20))
        advance_part_step(Parts.objects.get(pk=p.pk), operator=self.user, skip_gate_check=True)
        return Parts.objects.get(pk=p.pk)

    def test_after_its_re_verification_a_later_step_samples_normally(self):
        # Follow-up ruling 2026-12-09: verified once at the step that found it; a later,
        # unrelated inspection step isn't forced by the rework in its history.
        final = self._step("Final", 4, sampling_required=True)
        self._edge(self.pack, final)
        rs = SamplingRuleSet.objects.create(tenant=self.tenant, part_type=self.pt,
                                            process=self.process, step=final,
                                            name="final 1 in 1000", active=True)
        SamplingRule.objects.create(tenant=self.tenant, ruleset=rs, rule_type="EVERY_NTH_PART",
                                    value=1000, order=1)
        p = self._unit("U-LATER")
        v1 = self._visit(p, self.inspect, 1, done=True, at=timezone.now() - timedelta(hours=2))
        self._report(p, "FAIL", v1, at=timezone.now() - timedelta(minutes=110))
        self._visit(p, self.rework, 1, done=True, at=timezone.now() - timedelta(minutes=90))
        v2 = self._visit(p, self.inspect, 2, done=True, at=timezone.now() - timedelta(minutes=60))
        self._report(p, "PASS", v2, at=timezone.now() - timedelta(minutes=58))   # re-verified
        p = self._arrive_from(p, self.pack)
        self.assertEqual(p.step, final)
        self.assertFalse(p.requires_sampling)

    def test_first_arrival_isnt_picked(self):
        before = self._step("Machine", 0)
        self._edge(before, self.inspect)
        p = self._arrive_from(self._unit("U-FIRST"), before)
        self.assertEqual(p.step, self.inspect)
        self.assertFalse(p.requires_sampling)

    def test_back_from_rework_is_inspected_and_its_report_routes_it(self):
        from Tracker.services.mes.gates import GateCode, release_blockers
        p = self._unit()
        v1 = self._visit(p, self.inspect, 1, done=True,
                         at=timezone.now() - timedelta(hours=1))
        self._report(p, "FAIL", v1, at=timezone.now() - timedelta(minutes=50))
        p = self._arrive_from(p, self.rework)
        self.assertEqual(p.step, self.inspect)
        self.assertTrue(p.requires_sampling)
        v2 = StepExecution.get_current_execution(p)
        self.assertIn(GateCode.SAMPLING_REQUIRED,
                      [b.code for b in release_blockers(self.inspect, v2, self.wo)])
        self._report(p, "PASS", v2)
        self.assertNotIn(GateCode.SAMPLING_REQUIRED,
                         [b.code for b in release_blockers(self.inspect, v2, self.wo)])
        self.assertEqual(Parts.objects.get(pk=p.pk).get_next_step(), self.pack)

    def test_a_rework_split_unit_is_inspected(self):
        from Tracker.models import WorkOrder
        before = self._step("Machine", 0)
        self._edge(before, self.inspect)
        p = self._unit("U-SPLIT")
        WorkOrder.objects.filter(pk=self.wo.pk).update(split_reason="REWORK",
                                                       split_at=timezone.now() - timedelta(hours=1))
        p = self._arrive_from(p, before)
        self.assertTrue(p.requires_sampling)
        self.assertEqual(p.part_status, PartsStatus.IN_PROGRESS)
