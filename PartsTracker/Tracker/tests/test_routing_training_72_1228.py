"""Batch 72 — routing, sampling and training round 1: step-arrival sampling counts a part
by its work-order position; a draft drops an inherited step; the requirement lock on
both paths; deleted training types stop gating; work-instruction measurement ids follow
a fork; duplicates copy process training; only a same-or-higher renewal hides an expiry;
a calculated expiry is recalculated; absent nodes leave the routing alone."""
import uuid
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class OnePieceFlowSamplingTests(SimpleTestCase):
    """A 10-unit work order, one unit at the step at a time."""

    def _sample(self, rule_type, value, position, quantity=10):
        from Tracker.services.mes.sampling_applier import SamplingFallbackApplier
        applier = SamplingFallbackApplier.__new__(SamplingFallbackApplier)
        applier.part = SimpleNamespace(id=uuid.uuid4(), work_order=SimpleNamespace(quantity=quantity))
        rule = SimpleNamespace(id=uuid.uuid4(), rule_type=rule_type, value=value)
        with mock.patch("Tracker.services.dwi.sampling_decisions._cohort_position", return_value=position):
            return applier._should_sample(rule)

    def test_every_fifth_samples_the_fifth_and_tenth(self):
        picked = [p for p in range(1, 11) if self._sample("EVERY_NTH_PART", 5, p)]
        self.assertEqual(picked, [5, 10])

    def test_first_and_last_n_and_exact_count_dont_sample_everyone(self):
        self.assertEqual([p for p in range(1, 11) if self._sample("FIRST_N_PARTS", 2, p)], [1, 2])
        self.assertEqual([p for p in range(1, 11) if self._sample("LAST_N_PARTS", 2, p)], [9, 10])
        self.assertEqual(sum(self._sample("EXACT_COUNT", 3, p) for p in range(1, 11)), 3)

    def test_no_planned_quantity_inspects(self):
        self.assertTrue(self._sample("LAST_N_PARTS", 2, 4, quantity=0))


class BlockRefTests(SimpleTestCase):

    def test_both_reference_forms_are_remapped(self):
        from Tracker.services.dwi.block_refs import remap_measurement_refs
        old, new = uuid.uuid4(), uuid.uuid4()
        blocks = {"type": "doc", "content": [
            {"type": "measurementInput", "attrs": {"measurement_definition_id": str(old)}},
            {"type": "computedValue", "attrs": {"variables": [
                {"source": "measurement_definition", "source_id": str(old)},
                {"source": "manual", "source_id": str(old)}]}}]}
        out, changed = remap_measurement_refs(blocks, {old: new})
        self.assertTrue(changed)
        self.assertEqual(out["content"][0]["attrs"]["measurement_definition_id"], str(new))
        variables = out["content"][1]["attrs"]["variables"]
        self.assertEqual((variables[0]["source_id"], variables[1]["source_id"]), (str(new), str(old)))


class TrainingTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.models import PartTypes, Processes, Steps, ProcessStep, TrainingType
        with tenant_context(self.tenant_a.id):
            self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT72")
            self.approved = Processes.objects.create(tenant=self.tenant_a, name="Approved 72",
                                                     part_type=self.pt, status="APPROVED")
            self.draft = Processes.objects.create(tenant=self.tenant_a, name="Draft 72", part_type=self.pt)
            self.step = Steps.objects.create(tenant=self.tenant_a, name="Weld 72", part_type=self.pt)
            ProcessStep.objects.create(process=self.approved, step=self.step, order=1)
            self.tt = TrainingType.objects.create(tenant=self.tenant_a, name="Welding 72", validity_period_days=365)

    def test_a_requirement_cant_be_moved_onto_or_imported_for_an_approved_step_or_process(self):
        from rest_framework.exceptions import ValidationError
        from Tracker.viewsets.training import _require_requirement_editable
        with tenant_context(self.tenant_a.id):
            with self.assertRaises(ValidationError):
                _require_requirement_editable(SimpleNamespace(step=None, process=self.draft), {"step": self.step})
            with self.assertRaises(ValidationError):
                _require_requirement_editable(values={"process": self.approved})
            _require_requirement_editable(values={"process": self.draft})   # a draft is fine

    def test_a_deleted_training_type_stops_gating_and_takes_its_requirements(self):
        from Tracker.models import TrainingRequirement, TrainingType
        from Tracker.services.training import archive_training_type, get_required_training
        with tenant_context(self.tenant_a.id):
            req = TrainingRequirement.objects.create(tenant=self.tenant_a, training_type=self.tt, step=self.step)
            self.assertIn(self.tt, get_required_training(self.step))
            TrainingType.objects.filter(pk=self.tt.pk).update(archived=True)    # deleted by any path
            self.assertEqual(get_required_training(self.step), {})
            TrainingType.objects.filter(pk=self.tt.pk).update(archived=False)
            archive_training_type(TrainingType.objects.get(pk=self.tt.pk))
            req.refresh_from_db()
            self.assertTrue(req.archived)

    def test_duplicating_a_process_copies_its_training(self):
        from Tracker.models import TrainingRequirement
        from Tracker.services.mes.processes import duplicate_process
        with tenant_context(self.tenant_a.id):
            TrainingRequirement.objects.create(tenant=self.tenant_a, training_type=self.tt, process=self.draft)
            copy = duplicate_process(self.draft, user=self.user_a) if _takes_user() else duplicate_process(self.draft)
            self.assertTrue(TrainingRequirement.objects.filter(process=copy, training_type=self.tt,
                                                               archived=False).exists())

    def _record(self, level, completed, expires=None):
        from Tracker.services.training import create_training_record
        return create_training_record(tenant=self.tenant_a, user=self.user_a, training_type=self.tt,
                                      level=level, completed_date=completed, expires_date=expires)

    def test_only_a_same_or_higher_level_renewal_hides_an_expiring_record(self):
        from Tracker.services.training import training_renewed
        with tenant_context(self.tenant_a.id):
            old = self._record(2, date(2026, 1, 10))
            self._record(1, date(2026, 12, 1))
            self.assertFalse(training_renewed(old))
            self._record(2, date(2026, 12, 2))
            self.assertTrue(training_renewed(old))

    def test_a_calculated_expiry_is_recalculated_and_a_typed_one_kept(self):
        from Tracker.services.training import update_training_record
        with tenant_context(self.tenant_a.id):
            calc = self._record(1, date(2026, 1, 1))
            self.assertTrue(calc.expiry_derived)
            update_training_record(calc, completed_date=date(2026, 2, 1), expires_date=calc.expires_date)
            self.assertEqual(calc.expires_date, date(2026, 2, 1) + timedelta(days=365))
            typed = self._record(1, date(2026, 1, 1), expires=date(2026, 6, 30))
            self.assertFalse(typed.expiry_derived)
            update_training_record(typed, completed_date=date(2026, 2, 1))
            self.assertEqual(typed.expires_date, date(2026, 6, 30))
            update_training_record(typed, expires_date=None)            # cleared: recalculated
            self.assertEqual(typed.expires_date, date(2026, 2, 1) + timedelta(days=365))


def _takes_user():
    import inspect
    from Tracker.services.mes.processes import duplicate_process
    return "user" in inspect.signature(duplicate_process).parameters


class RoutingTests(TenantTestCase):

    def test_a_save_without_nodes_leaves_the_routing_alone(self):
        from Tracker.models import PartTypes, Processes, ProcessStep, Steps
        from Tracker.services.mes.processes import update_process_with_steps
        with tenant_context(self.tenant_a.id):
            pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT72r")
            draft = Processes.objects.create(tenant=self.tenant_a, name="Draft 72r", part_type=pt)
            step = Steps.objects.create(tenant=self.tenant_a, name="Cut 72", part_type=pt)
            ProcessStep.objects.create(process=draft, step=step, order=1)
            update_process_with_steps(draft, {"name": "Draft 72r renamed"})
            self.assertTrue(ProcessStep.objects.filter(process=draft, step=step).exists())

    def test_a_draft_may_drop_a_step_an_earlier_version_ran(self):
        from Tracker.models import PartTypes, Processes, ProcessStep, Steps, StepExecution, WorkOrder, Parts
        from Tracker.services.mes.steps import remove_step_from_process
        with tenant_context(self.tenant_a.id):
            pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT72d")
            v1 = Processes.objects.create(tenant=self.tenant_a, name="Proc 72d", part_type=pt, status="APPROVED")
            draft = Processes.objects.create(tenant=self.tenant_a, name="Proc 72d", part_type=pt)
            step = Steps.objects.create(tenant=self.tenant_a, name="Deburr 72", part_type=pt)
            ProcessStep.objects.create(process=v1, step=step, order=1)
            ProcessStep.objects.create(process=draft, step=step, order=1)
            wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-72d", quantity=1, process=v1)
            part = Parts.objects.create(tenant=self.tenant_a, ERP_id="P-72d", work_order=wo, part_type=pt, step=step)
            StepExecution.objects.create(tenant=self.tenant_a, part=part, step=step)
            remove_step_from_process(draft, [step.id])
            self.assertFalse(ProcessStep.objects.filter(process=draft, step=step).exists())
            with self.assertRaises(ValueError):
                remove_step_from_process(v1, [step.id])
