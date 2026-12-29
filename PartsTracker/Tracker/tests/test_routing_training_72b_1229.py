"""Batch 72 fix-up — rules add up; positions as planned through a split; a draft-only
step exports by its ID; completion-only renewals; a deleted type's records stop
reminding; the form's new steps; edges leave with their step; process training in the
solver's pools; a deleted ruleset takes its fallback and triggers; going live through
the service."""
from datetime import date, timedelta
from decimal import Decimal

from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class _Routing(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.models import PartTypes, Processes, ProcessStep, Steps
        with tenant_context(self.tenant_a.id):
            self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT72b")
            self.proc = Processes.objects.create(tenant=self.tenant_a, name="Line 72b", part_type=self.pt,
                                                 status="APPROVED")
            self.step = Steps.objects.create(tenant=self.tenant_a, name="Inspect 72b", part_type=self.pt)
            ProcessStep.objects.create(process=self.proc, step=self.step, order=1)

    def _wo(self, erp, qty, parent=None):
        from Tracker.models import Parts, WorkOrder
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id=erp, quantity=qty, process=self.proc,
                                      parent_workorder=parent)
        parts = [Parts.objects.create(tenant=self.tenant_a, ERP_id=f"{erp}-{i}", work_order=wo,
                                      part_type=self.pt, step=self.step) for i in range(qty)]
        return wo, parts


class SamplingTests(_Routing):

    def test_the_rules_add_up(self):
        """"First 1 + every 3rd": unit 3 is sampled — the first-1 that didn't select it
        no longer stops the later rule."""
        from Tracker.models import SamplingRuleSet
        from Tracker.services.mes.sampling_applier import SamplingFallbackApplier
        with tenant_context(self.tenant_a.id):
            SamplingRuleSet.create_with_rules(
                part_type=self.pt, process=self.proc, step=self.step, name="R72b",
                rules=[{"rule_type": "FIRST_N_PARTS", "value": 1}, {"rule_type": "EVERY_NTH_PART", "value": 3}])
            _, parts = self._wo("WO-72b-A", 6)
            picked = [i + 1 for i, p in enumerate(parts)
                      if SamplingFallbackApplier(part=p).evaluate()["requires_sampling"]]
            self.assertEqual(picked, [1, 3, 6])

    def test_positions_stay_as_planned_through_a_split(self):
        from Tracker.models import WorkOrder
        from Tracker.services.dwi.sampling_decisions import _cohort_position, _planned_cohort_size
        with tenant_context(self.tenant_a.id):
            parent, parts = self._wo("WO-72b-S", 10)
            child = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-72b-S1", quantity=5,
                                             process=self.proc, parent_workorder=parent)
            for p in parts[5:]:
                p.work_order = child
                p.save(update_fields=["work_order"])
            WorkOrder.objects.filter(pk=parent.pk).update(quantity=5)
            tenth = parts[9]
            tenth.refresh_from_db()
            self.assertEqual((_cohort_position(tenth), _planned_cohort_size(tenth)), (10, 10))


class StepRefTests(_Routing):

    def test_a_draft_only_step_is_written_by_its_id(self):
        from Tracker.models import Processes, ProcessStep, Steps
        from Tracker.services.step_refs import step_refs
        with tenant_context(self.tenant_a.id):
            draft = Processes.objects.create(tenant=self.tenant_a, name="Line 72b", part_type=self.pt)
            new = Steps.objects.create(tenant=self.tenant_a, name="Inspect 72b", part_type=self.pt)
            ProcessStep.objects.create(process=draft, step=new, order=1)
            ProcessStep.objects.create(process=draft, step=self.step, order=2)
            refs = step_refs([self.step.id, new.id])
            self.assertEqual(refs[new.id], str(new.id))
            self.assertEqual(refs[self.step.id], "Line 72b > Inspect 72b")


class ProcessEditTests(_Routing):

    def test_the_forms_new_steps_are_created_and_a_removed_step_takes_its_edges(self):
        from Tracker.models import Processes, ProcessStep, StepEdge, Steps
        from Tracker.services.mes.processes import update_process_with_steps
        with tenant_context(self.tenant_a.id):
            draft = Processes.objects.create(tenant=self.tenant_a, name="Draft 72b", part_type=self.pt)
            a = Steps.objects.create(tenant=self.tenant_a, name="A 72b", part_type=self.pt)
            b = Steps.objects.create(tenant=self.tenant_a, name="B 72b", part_type=self.pt)
            ProcessStep.objects.create(process=draft, step=a, order=1)
            ProcessStep.objects.create(process=draft, step=b, order=2)
            StepEdge.objects.create(process=draft, from_step=a, to_step=b)
            update_process_with_steps(draft, {"nodes": [
                {"id": str(a.id), "name": "A 72b", "order": 1},
                {"id": -2, "name": "C 72b", "order": 2}]})
            self.assertTrue(ProcessStep.objects.filter(process=draft, step__name="C 72b").exists())
            self.assertFalse(StepEdge.objects.filter(process=draft, to_step=b).exists())


class TrainingTests(_Routing):

    def setUp(self):
        super().setUp()
        from Tracker.models import TrainingType
        with tenant_context(self.tenant_a.id):
            self.tt = TrainingType.objects.create(tenant=self.tenant_a, name="Safety 72b",
                                                  validity_period_days=365, completion_only=True)

    def _record(self, level, completed):
        from Tracker.services.training import create_training_record
        return create_training_record(tenant=self.tenant_a, user=self.user_a, training_type=self.tt,
                                      level=level, completed_date=completed)

    def test_any_newer_completion_renews_a_completion_only_training(self):
        from Tracker.services.training import training_renewed
        with tenant_context(self.tenant_a.id):
            old = self._record(3, date(2026, 1, 5))
            self._record(1, date(2026, 12, 1))
            self.assertTrue(training_renewed(old))

    def test_a_deleted_types_records_stop_reminding_and_leave_the_lists(self):
        from Tracker.models import TrainingRecord, TrainingType
        from Tracker.services.training import notify_expiring_training
        from Tracker.viewsets.training import _not_superseded
        with tenant_context(self.tenant_a.id):
            rec = self._record(1, date.today() - timedelta(days=360))
            TrainingType.objects.filter(pk=self.tt.pk).update(archived=True)
            rec.refresh_from_db()
            self.assertFalse(notify_expiring_training(rec))
            self.assertFalse(_not_superseded(TrainingRecord.objects.filter(pk=rec.pk)).exists())

    def test_the_solvers_pools_count_process_training(self):
        from Tracker.models import TrainingRequirement, TrainingType
        from Tracker.services.scheduling.data import get_step_operator_pools
        with tenant_context(self.tenant_a.id):
            tt = TrainingType.objects.create(tenant=self.tenant_a, name="Line cert 72b")
            TrainingRequirement.objects.create(tenant=self.tenant_a, training_type=tt, process=self.proc)
            self.assertIn(self.step.id, get_step_operator_pools(self.tenant_a))


class RulesetLifecycleTests(_Routing):

    def test_deleting_a_primary_takes_its_fallback_and_triggers(self):
        from Tracker.models import SamplingRuleSet, SamplingTriggerState
        from Tracker.services.mes.sampling_ruleset import archive_sampling_ruleset
        with tenant_context(self.tenant_a.id):
            fb = SamplingRuleSet.create_with_rules(part_type=self.pt, process=self.proc, step=self.step,
                                                   name="FB 72b", is_fallback=True,
                                                   rules=[{"rule_type": "PERCENTAGE", "value": 100}])
            primary = SamplingRuleSet.create_with_rules(part_type=self.pt, process=self.proc, step=self.step,
                                                        name="P 72b", fallback_ruleset=fb,
                                                        rules=[{"rule_type": "EVERY_NTH_PART", "value": 5}])
            wo, _ = self._wo("WO-72b-T", 1)
            trig = SamplingTriggerState.objects.create(tenant=self.tenant_a, ruleset=fb, work_order=wo,
                                                       step=self.step, active=True)
            archive_sampling_ruleset(primary)
            fb.refresh_from_db()
            trig.refresh_from_db()
            self.assertEqual((fb.archived, trig.active), (True, False))

    def test_going_live_deactivates_the_peer(self):
        from Tracker.models import SamplingRuleSet
        from Tracker.services.mes.sampling_ruleset import activate_sampling_ruleset
        with tenant_context(self.tenant_a.id):
            old = SamplingRuleSet.create_with_rules(part_type=self.pt, process=self.proc, step=self.step,
                                                    name="Old 72b", rules=[{"rule_type": "EVERY_NTH_PART", "value": 5}])
            new = SamplingRuleSet.create_with_rules(part_type=self.pt, process=self.proc, step=self.step,
                                                    name="New 72b", active=False,
                                                    rules=[{"rule_type": "EVERY_NTH_PART", "value": 2}])
            activate_sampling_ruleset(new)
            old.refresh_from_db()
            self.assertFalse(old.active)
