"""N9: a unit leaves a step only if its work there was recorded — the visit started or
completed, or a substep recorded on it — or the step has no work content at all (no
substeps: the true pass-through). A step whose only instruction is optional, or a batch
step, is never passed through unseen (rulings 11/03 and 12/30)."""
from Tracker.models import StepExecution, SubstepScope
from Tracker.services.mes.advancement import try_advance_lot
from Tracker.tests.test_advancement_engine import (
    AdvancementEngineBase, _build_lot, _complete_substeps_for_part,
)


class NotWorkedHereTests(AdvancementEngineBase):

    def _lot(self, erp, *, num_parts=1, override=None):
        lot = _build_lot(tenant=self.tenant, user=self.user, part_type=self.part_type, num_steps=3,
                         num_parts=num_parts, substeps_override=override, terminal_last=True, wo_erp_id=erp)
        _complete_substeps_for_part(tenant=self.tenant, user=self.user, part=lot['parts'][0],
                                    substeps=lot['substeps_by_step'][0])
        return lot

    def _advance(self, lot, step):
        return try_advance_lot(work_order_id=str(lot['wo'].id), step_id=str(step.id),
                               tenant_id=str(self.tenant.id), operator=self.user)

    def _optional(self, lot, i, scope=SubstepScope.SAMPLED):
        for s in lot['substeps_by_step'][i]:
            s.is_optional = True
            s.scope = scope
            s.save(update_fields=['is_optional', 'scope'])

    def test_the_cascade_stops_at_a_step_whose_only_instruction_is_optional(self):
        lot = self._lot("WO-N9a", override={0: 1, 1: 1, 2: 0})
        self._optional(lot, 1)
        self._advance(lot, lot['steps'][0])
        part = lot['parts'][0]
        part.refresh_from_db()
        self.assertEqual(part.step_id, lot['steps'][1].id, "passed through a step with work content, unseen")

    def test_the_cascade_stops_at_a_batch_step(self):
        lot = self._lot("WO-N9b", override={0: 1, 1: 1, 2: 0})
        self._optional(lot, 1, scope=SubstepScope.BATCH)
        self._advance(lot, lot['steps'][0])
        part = lot['parts'][0]
        part.refresh_from_db()
        self.assertEqual(part.step_id, lot['steps'][1].id, "passed a batch step without a load")

    def test_an_unstarted_lot_mate_does_not_leave_with_the_lot(self):
        lot = self._lot("WO-N9c", num_parts=2, override={0: 1, 1: 0, 2: 0})
        self._optional(lot, 0)
        StepExecution.objects.filter(pk=lot['execs'][1].pk).update(status='PENDING', started_at=None)
        result = self._advance(lot, lot['steps'][0])
        mate = lot['parts'][1]
        mate.refresh_from_db()
        self.assertEqual(mate.step_id, lot['steps'][0].id,
                         f"a unit nobody started left the step: now at {mate.step}, {mate.part_status}; "
                         f"{result}; its visits {list(StepExecution.objects.filter(part=mate).values_list('step__name', 'status', 'started_at'))}")

    def test_a_step_with_no_work_content_still_passes_through(self):
        lot = self._lot("WO-N9d", override={0: 1, 1: 0, 2: 0})
        self._advance(lot, lot['steps'][0])
        part = lot['parts'][0]
        part.refresh_from_db()
        self.assertEqual(part.step_id, lot['steps'][2].id, "a step with nothing to do held the unit")
