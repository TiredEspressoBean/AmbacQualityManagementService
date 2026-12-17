"""Shop floor round 4 — 2026-12-17 (batch 56). Each test failed on the code before its
change (batch 55's)."""
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.utils import timezone

from Tracker.models import Parts, PartsStatus, StepExecution, WorkOrder, WorkOrderStatus
from Tracker.tests.base import make_disposition
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep

_AUTH = {'authorized': True, 'missing': [], 'verified': []}


class _Route(_AtAStep):
    """Check (lot moves together) → Done (terminal), on the fixture's work order."""

    def setUp(self):
        super().setUp()
        from Tracker.models import ProcessStep, Steps
        Steps.objects.filter(pk=self.step.pk).update(requires_batch_completion=True)
        self.step.refresh_from_db()
        self.done = Steps.objects.create(tenant=self.tenant_a, part_type=self.pt, name="Done",
                                         is_terminal=True, terminal_status="completed")
        ProcessStep.objects.create(process=self.wo.process, step=self.done, order=2)

    def _at(self, sn, step=None, status=PartsStatus.IN_PROGRESS):
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id=sn, part_type=self.pt,
                                    work_order=self.wo, step=step or self.step, part_status=status)
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=step or self.step,
                                     visit_number=1, status="IN_PROGRESS", training_authorization=_AUTH)
        return part


# --- 1: a correction out of the work re-offers the lot -------------------------------------------

class CorrectionReoffersTests(_Route):

    def test_correcting_a_unit_into_stock_moves_its_staged_lot_mate_on(self):
        from Tracker.services.mes.part_status import correct_status
        from Tracker.services.mes.parts import advance_part_step
        staged, other = self._at("P-56-1A"), self._at("P-56-1B")
        self.assertEqual(advance_part_step(staged, operator=self.user_a, skip_gate_check=True),
                         "marked_ready")
        correct_status(self.tenant_a.id, [other.id], PartsStatus.IN_STOCK,
                       reason="Was finished and put away last week", user=self.user_a)
        staged.refresh_from_db()
        self.assertNotEqual(staged.step_id, self.step.pk)


# --- 2: a rework finished at the route's last step ----------------------------------------------

class ReworkAtTheEndTests(_Route):

    def test_rework_done_at_the_last_step_closes_and_completes(self):
        from Tracker.services.mes.parts import advance_part_step
        part = self._at("P-56-2", step=self.done, status=PartsStatus.REWORK_NEEDED)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.done, disposition_type="REWORK",
                             decision_authorized_by=self.user_a, current_state="IN_PROGRESS")
        # Containment recorded, as closing needs (its own blocker, not this one's).
        from Tracker.services.qms.ncr import record_containment
        record_containment(d.ncr, action="Unit tagged and held", user=self.user_a)
        d.refresh_from_db()
        advance_part_step(part, operator=self.user_a, skip_gate_check=True)
        part.refresh_from_db()
        d.refresh_from_db()
        self.assertEqual((part.part_status, d.current_state), (PartsStatus.COMPLETED, "CLOSED"))


# --- 3, 4, 5: splitting an order and undoing it -------------------------------------------------

class SplitTests(_AtAStep):

    def _units(self, n):
        for i in range(n):
            self._part(f"P-56-S{i}", PartsStatus.PENDING)

    def test_a_split_takes_its_units_off_the_parents_count(self):                      # 3
        from Tracker.services.mes.work_order import split_work_order, undo_split
        self._units(3)
        child = split_work_order(self.wo, "QUANTITY", self.user_a, "WO-P-1", quantity=1)
        self.wo.refresh_from_db()
        self.assertEqual(self.wo.quantity, 2)
        undo_split(child, self.user_a)
        self.wo.refresh_from_db()
        self.assertEqual(self.wo.quantity, 3)

    def test_a_child_of_a_deleted_split_isnt_undone_onto_it(self):                     # 4
        from Tracker.services.mes.work_order import split_work_order, undo_split
        self._units(3)
        child = split_work_order(self.wo, "QUANTITY", self.user_a, "WO-P-1", quantity=2)
        WorkOrder.objects.filter(pk=self.wo.pk).update(archived=True)  # tenant-safe: fixture
        with self.assertRaisesMessage(ValueError, "has been deleted"):
            undo_split(WorkOrder.objects.get(pk=child.pk), self.user_a)

    def test_a_child_split_again_isnt_undone_first(self):                              # 4
        from Tracker.services.mes.work_order import split_work_order, undo_split
        self._units(3)
        child = split_work_order(self.wo, "QUANTITY", self.user_a, "WO-P-1", quantity=2)
        split_work_order(child, "QUANTITY", self.user_a, "WO-P-1-1", quantity=1)
        with self.assertRaisesMessage(ValueError, "was split again"):
            undo_split(WorkOrder.objects.get(pk=child.pk), self.user_a)

    def test_a_child_with_a_shipped_unit_isnt_undone(self):                            # 5
        from Tracker.services.mes.work_order import split_work_order, undo_split
        self._units(3)
        child = split_work_order(self.wo, "QUANTITY", self.user_a, "WO-P-1", quantity=1)
        Parts.objects.filter(work_order=child).update(part_status=PartsStatus.SHIPPED)  # tenant-safe: fixture
        with self.assertRaises(ValueError):
            undo_split(WorkOrder.objects.get(pk=child.pk), self.user_a)
        self.assertTrue(Parts.objects.filter(work_order=child).exists())


# --- 6: arriving at a step judges sampling there ------------------------------------------------

class ArrivalSamplingTests(_AtAStep):

    def test_routing_to_rework_re_judges_sampling(self):
        from Tracker.models import Steps
        from Tracker.services.mes.splits import move_split_part_to_rework
        rework = Steps.objects.create(tenant=self.tenant_a, part_type=self.pt, name="Rework",
                                      step_type="REWORK")
        part = self._part("P-56-6", PartsStatus.QUARANTINED)
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                     visit_number=1, status="IN_PROGRESS")
        Parts.objects.filter(pk=part.pk).update(requires_sampling=True)  # tenant-safe: judged at Check
        part.refresh_from_db()
        move_split_part_to_rework(part, rework, self.user_a, why="failed the check")
        part.refresh_from_db()
        self.assertFalse(part.requires_sampling)   # no plan at Rework


# --- 7: a finished visit counts only where the unit stands ---------------------------------------

class FinishedVisitTests(_AtAStep):

    def test_a_visit_finished_at_an_earlier_step_isnt_carried_on_from(self):
        from Tracker.models import RecordEdit, Steps
        from Tracker.services.mes.part_status import released_finished_visit
        r1 = Steps.objects.create(tenant=self.tenant_a, part_type=self.pt, name="R1")
        part = self._part("P-56-7", PartsStatus.IN_PROGRESS)
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step, visit_number=1,
                                     status="COMPLETED", exited_at=timezone.now())
        Parts.objects.filter(pk=part.pk).update(step=r1)  # tenant-safe: split onto a rework routing
        part.refresh_from_db()
        RecordEdit.objects.create(tenant=self.tenant_a, content_type=ContentType.objects.get_for_model(Parts),
                                  object_id=part.id, field_name="part_status", old_value="ON_HOLD",
                                  new_value="IN_PROGRESS", reason="Released", edited_by=self.user_a)
        self.assertIsNone(released_finished_visit(part))


# --- 8: a core's refusal in the lot path is the lot's blocker ------------------------------------

class CohortRefusalTests(_Route):

    def test_a_validation_refusal_blocks_the_lot_instead_of_raising(self):
        from Tracker.services.mes.advancement import try_advance_lot
        self._at("P-56-8A")
        self._at("P-56-8B")
        with mock.patch("Tracker.services.mes.parts.advance_part_step",
                        side_effect=ValidationError("Core awaiting authorisation")):
            result = try_advance_lot(work_order_id=str(self.wo.id), step_id=str(self.step.id),
                                     tenant_id=str(self.tenant_a.id), operator=self.user_a)
        self.assertEqual(result.status, "blocked")
        self.assertIn("Core awaiting authorisation", sum(result.blockers_by_part.values(), []))
