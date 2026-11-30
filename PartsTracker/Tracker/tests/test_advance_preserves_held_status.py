"""advance_part_step must preserve HELD lifecycle statuses on step transition.

Prior behavior: `advance_part_step` unconditionally set `part_status =
IN_PROGRESS` on every step transition (also COMPLETED at a terminal step and
READY_FOR_NEXT_STEP for batch-completion holds). That silently "healed"
QUARANTINED and REWORK_NEEDED/REWORK_IN_PROGRESS parts as they walked
through the process — a QUARANTINED part at a step with
block_on_quarantine=False would advance and become IN_PROGRESS, defeating
the block_on_quarantine gate at every subsequent step.

Held statuses (QUARANTINED, REWORK_NEEDED, REWORK_IN_PROGRESS) mark
lifecycle state set by the disposition cascade or the rework routing;
only those mechanisms should clear them. A step transition alone must not.
"""
from django.contrib.auth import get_user_model

from Tracker.models import (
    PartTypes, Parts, PartsStatus, Processes, ProcessStep,
    StepExecution, Steps, Tenant, WorkOrder, WorkOrderStatus,
)
from Tracker.services.mes.parts import advance_part_step
from Tracker.tests.base import TenantContextMixin, VectorTestCase


class AdvancePartStepPreservesHeldStatusTests(TenantContextMixin, VectorTestCase):
    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(
            name="Hold Preserve", slug="hold-preserve", tier="PRO",
        )
        self.set_tenant_context(self.tenant)
        User = get_user_model()
        self.user = User.objects.create_user(
            username="hp-op", email="hp@op.test", password="x", tenant=self.tenant,
        )
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Widget")
        self.process = Processes.objects.create(
            tenant=self.tenant, name="P-HP", part_type=self.pt,
        )
        self.step_a = Steps.objects.create(
            tenant=self.tenant, part_type=self.pt, name="A", step_type="TASK",
            # block_on_quarantine=False (default) — this is exactly the shape
            # that exposed the bug: gate lets a quarantined part leave, but
            # the transition then clobbered the quarantine.
        )
        self.step_b = Steps.objects.create(
            tenant=self.tenant, part_type=self.pt, name="B", step_type="TASK",
        )
        self.terminal = Steps.objects.create(
            tenant=self.tenant, part_type=self.pt, name="Done", step_type="TASK",
            is_terminal=True, terminal_status='completed',
        )
        self.batch_step = Steps.objects.create(
            tenant=self.tenant, part_type=self.pt, name="Batch", step_type="TASK",
            requires_batch_completion=True,
        )
        ProcessStep.objects.create(process=self.process, step=self.step_a, order=1)
        ProcessStep.objects.create(process=self.process, step=self.step_b, order=2)
        ProcessStep.objects.create(process=self.process, step=self.batch_step, order=3)
        ProcessStep.objects.create(process=self.process, step=self.terminal, order=4)
        self.wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id="WO-HP-1",
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=1, process=self.process,
        )

    def _make_part(self, erp, step, status):
        p = Parts.objects.create(
            tenant=self.tenant, ERP_id=erp, part_type=self.pt,
            work_order=self.wo, step=step, part_status=status,
        )
        StepExecution.objects.create(
            tenant=self.tenant, part=p, step=step, visit_number=1,
            status="IN_PROGRESS",
            training_authorization={'authorized': True, 'missing': [], 'verified': []},
        )
        return p

    def test_step_transition_preserves_quarantined_status(self):
        """The core bug: QUARANTINED part advances step_a → step_b (source
        allows it because block_on_quarantine=False), but must NOT be
        silently marked IN_PROGRESS by the transition. Its quarantine hold
        follows it."""
        p = self._make_part('P-HP-Q', self.step_a, PartsStatus.QUARANTINED)
        advance_part_step(p, operator=self.user, skip_gate_check=True)
        p.refresh_from_db()
        self.assertEqual(p.step, self.step_b, 'part physically routed to next step')
        self.assertEqual(p.part_status, PartsStatus.QUARANTINED,
                         'quarantine hold must survive the step transition')

    def test_step_transition_preserves_rework_needed(self):
        p = self._make_part('P-HP-RN', self.step_a, PartsStatus.REWORK_NEEDED)
        advance_part_step(p, operator=self.user, skip_gate_check=True)
        p.refresh_from_db()
        self.assertEqual(p.step, self.step_b)
        self.assertEqual(p.part_status, PartsStatus.REWORK_NEEDED)

    def test_step_transition_preserves_rework_in_progress(self):
        p = self._make_part('P-HP-RIP', self.step_a, PartsStatus.REWORK_IN_PROGRESS)
        advance_part_step(p, operator=self.user, skip_gate_check=True)
        p.refresh_from_db()
        self.assertEqual(p.step, self.step_b)
        self.assertEqual(p.part_status, PartsStatus.REWORK_IN_PROGRESS)

    def test_step_transition_still_sets_in_progress_for_workable_statuses(self):
        """Regression guard: the guard must not over-apply. A PENDING or
        AWAITING_QA part should still get IN_PROGRESS on the transition,
        since that's the intended workable state on the destination step."""
        for status in (PartsStatus.PENDING, PartsStatus.AWAITING_QA,
                       PartsStatus.READY_FOR_NEXT_STEP):
            p = self._make_part(f'P-HP-{status}', self.step_a, status)
            advance_part_step(p, operator=self.user, skip_gate_check=True)
            p.refresh_from_db()
            self.assertEqual(p.part_status, PartsStatus.IN_PROGRESS,
                             f'{status} should transition to IN_PROGRESS')

    def test_terminal_step_preserves_quarantined(self):
        """A QUARANTINED part reaching a terminal step must not be silently
        marked COMPLETED. Only an explicit SCRAP disposition should
        terminalize a quarantined part."""
        p = self._make_part('P-HP-TQ', self.terminal, PartsStatus.QUARANTINED)
        advance_part_step(p, operator=self.user, skip_gate_check=True)
        p.refresh_from_db()
        self.assertEqual(p.part_status, PartsStatus.QUARANTINED,
                         'terminal step must not clear the quarantine hold')

    def test_terminal_step_still_completes_workable_parts(self):
        p = self._make_part('P-HP-TW', self.terminal, PartsStatus.IN_PROGRESS)
        advance_part_step(p, operator=self.user, skip_gate_check=True)
        p.refresh_from_db()
        self.assertEqual(p.part_status, PartsStatus.COMPLETED)

    def test_batch_completion_preserves_quarantined(self):
        """A QUARANTINED part in a batch step must not be marked
        READY_FOR_NEXT_STEP by the batch-completion staging path."""
        p = self._make_part('P-HP-BQ', self.batch_step, PartsStatus.QUARANTINED)
        advance_part_step(p, operator=self.user, skip_gate_check=True)
        p.refresh_from_db()
        self.assertEqual(p.part_status, PartsStatus.QUARANTINED,
                         'batch-completion staging must not clear the quarantine hold')

    def test_a_lot_move_leaves_an_audit_entry_for_every_part(self):
        """E (ruling 2026-11-30): the lot moves by bulk_update, which skips save() and so
        the audit log; each lot-mate gets its own entry with the step and status moves."""
        from auditlog.models import LogEntry
        first = self._make_part('P-HP-LOT1', self.batch_step, PartsStatus.IN_PROGRESS)
        last = self._make_part('P-HP-LOT2', self.batch_step, PartsStatus.IN_PROGRESS)
        self.assertEqual(advance_part_step(first, operator=self.user, skip_gate_check=True),
                         "marked_ready")
        advance_part_step(last, operator=self.user, skip_gate_check=True)
        for p in (first, last):
            p.refresh_from_db()
            self.assertEqual(p.step_id, self.terminal.id)
            moves = [e for e in LogEntry.objects.get_for_object(p)
                     if e.changes_dict.get('step', [None, None])[1] == str(self.terminal.id)]
            self.assertEqual(len(moves), 1, f"{p.ERP_id}: one audit entry for the lot move")
            self.assertEqual(moves[0].changes_dict['part_status'],
                             [PartsStatus.READY_FOR_NEXT_STEP, PartsStatus.IN_PROGRESS])
            self.assertEqual(moves[0].actor_id, self.user.id)

    def test_a_scrapped_part_left_at_a_batch_step_doesnt_strand_the_lot(self):
        """A scrapped (or split-off) part at a lot-moves-together step is never
        "ready"; counting it left every lot-mate at "marked ready" (hunt 2026-11-05)."""
        self._make_part('P-HP-SCRAP', self.batch_step, PartsStatus.SCRAPPED)
        live = self._make_part('P-HP-LIVE', self.batch_step, PartsStatus.IN_PROGRESS)
        outcome = advance_part_step(live, operator=self.user, skip_gate_check=True)
        live.refresh_from_db()
        self.assertNotEqual(outcome, "marked_ready")
        self.assertEqual(live.step_id, self.terminal.id)


class AHoldIsClearedOnlyByReleaseTests(TenantContextMixin, VectorTestCase):
    """User ruling 2026-11-30: only Release clears a person's hold. The operator's
    completion finishes the held part's visit, but the part stays held where it is and
    holds its lot; every other mover is refused; Release carries it on as the completion
    would have, and its lot with it."""

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Hold Rule", slug="hold-rule", tier="PRO")
        self.set_tenant_context(self.tenant)
        self.user = get_user_model().objects.create_user(
            username="hr-lead", email="hr@lead.test", password="x", tenant=self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Widget")
        self.process = Processes.objects.create(tenant=self.tenant, name="P-HR",
                                                part_type=self.pt)
        self.step_a = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="A",
                                           step_type="TASK")
        self.batch = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Wash",
                                          step_type="TASK", requires_batch_completion=True)
        self.step_b = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="B",
                                           step_type="TASK")
        self.done = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Done",
                                         step_type="TASK", is_terminal=True,
                                         terminal_status='completed')
        for i, st in enumerate((self.step_a, self.batch, self.step_b, self.done), start=1):
            ProcessStep.objects.create(process=self.process, step=st, order=i)
        self.wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id="WO-HR-1", workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=2, process=self.process)

    def _part(self, erp, step):
        p = Parts.objects.create(tenant=self.tenant, ERP_id=erp, part_type=self.pt,
                                 work_order=self.wo, step=step,
                                 part_status=PartsStatus.IN_PROGRESS)
        StepExecution.objects.create(
            tenant=self.tenant, part=p, step=step, visit_number=1, status="IN_PROGRESS",
            training_authorization={'authorized': True, 'missing': [], 'verified': []})
        return p

    def _hold(self, *parts):
        from Tracker.services.mes.part_status import hold_parts
        for r in hold_parts(self.tenant.id, [p.id for p in parts], reason="gauge suspect",
                            user=self.user):
            self.assertTrue(r.ok, r.error)

    def _release(self, *parts):
        from Tracker.services.mes.part_status import release_parts
        for r in release_parts(self.tenant.id, [p.id for p in parts], reason="gauge checked",
                               user=self.user):
            self.assertTrue(r.ok, r.error)

    def _complete(self, step):
        from Tracker.services.mes.advancement import try_advance_lot
        return try_advance_lot(work_order_id=str(self.wo.id), step_id=str(step.id),
                               tenant_id=str(self.tenant.id), operator=self.user)

    def _visit(self, part, step):
        return StepExecution.objects.filter(part=part, step=step).order_by('-visit_number').first()

    def test_completing_a_held_part_finishes_its_visit_and_keeps_it_held(self):
        p = self._part("HR-1", self.step_a)
        self._hold(p)
        result = self._complete(self.step_a)
        p.refresh_from_db()
        self.assertEqual((p.step_id, p.part_status), (self.step_a.id, PartsStatus.ON_HOLD))
        visit = self._visit(p, self.step_a)
        self.assertEqual((visit.status, visit.next_step_id), ("COMPLETED", self.batch.id))
        self.assertIn("is on hold", result.blockers_by_part[str(p.id)][0])

    def test_release_carries_it_on_and_draws_material_once(self):
        from unittest import mock
        p = self._part("HR-2", self.step_a)
        self._hold(p)
        def drawn_at_a(draw):
            return sum(1 for c in draw.call_args_list if c.args[1].id == self.step_a.id)

        with mock.patch("Tracker.services.mes.parts._consume_step_material") as draw:
            self._complete(self.step_a)
            self.assertEqual(drawn_at_a(draw), 1)
            self._release(p)
            self.assertEqual(drawn_at_a(draw), 1, "Release must not draw the step's material again")
        p.refresh_from_db()
        self.assertNotEqual(p.step_id, self.step_a.id)
        self.assertNotEqual(p.part_status, PartsStatus.ON_HOLD)

    def test_a_held_part_holds_its_lot_and_release_moves_the_lot(self):
        held, mate = self._part("HR-3", self.step_a), self._part("HR-4", self.step_a)
        self._hold(held)
        result = self._complete(self.step_a)
        for p in (held, mate):
            p.refresh_from_db()
            self.assertEqual(p.step_id, self.step_a.id, f"{p.ERP_id} rode the lot past a hold")
        self.assertIn("Lot held by HR-3", result.blockers_by_part[str(mate.id)][0])
        self._release(held)
        # Both leave the step, together. (Steps with no substeps are pass-through, so the
        # engine's cascade carries the lot on to the end.)
        held.refresh_from_db()
        mate.refresh_from_db()
        self.assertNotEqual(held.step_id, self.step_a.id)
        self.assertEqual((held.step_id, held.part_status), (mate.step_id, mate.part_status))
        self.assertNotEqual(held.part_status, PartsStatus.ON_HOLD)

    def test_at_a_batch_step_the_hold_waits_and_release_moves_the_batch(self):
        held, mate = self._part("HR-5", self.batch), self._part("HR-6", self.batch)
        self._hold(held)
        self._complete(self.batch)
        held.refresh_from_db()
        mate.refresh_from_db()
        self.assertEqual((held.step_id, held.part_status), (self.batch.id, PartsStatus.ON_HOLD))
        self.assertEqual(mate.step_id, self.batch.id)
        self.assertEqual(self._visit(held, self.batch).status, "COMPLETED")
        self._release(held)
        held.refresh_from_db()
        mate.refresh_from_db()
        self.assertNotEqual(held.step_id, self.batch.id)
        self.assertEqual((held.step_id, held.part_status), (mate.step_id, mate.part_status))
        self.assertNotEqual(held.part_status, PartsStatus.ON_HOLD)

    def test_release_waits_for_a_lot_mate_with_work_still_open(self):
        """Review 2026-11-30: on a lock-step step Release moved the released part alone,
        leaving a lot-mate with work still open behind. It waits for the lot."""
        held, mate = self._part("HR-9", self.step_a), self._part("HR-10", self.step_a)
        # The mate hasn't started its work here: no open visit (closed, not deleted —
        # a delete is a soft one and the visit would still read as open).
        from django.utils import timezone
        StepExecution.objects.filter(part=mate).update(status="CANCELLED", exited_at=timezone.now())
        self._hold(held)
        self._complete(self.step_a)                          # held finishes; the lot waits
        self._release(held)
        for p in (held, mate):
            p.refresh_from_db()
            self.assertEqual(p.step_id, self.step_a.id, f"{p.ERP_id} moved without its lot")
        self.assertEqual(held.part_status, PartsStatus.IN_PROGRESS)
        StepExecution.objects.create(            # the mate does its work and completes
            tenant=self.tenant, part=mate, step=self.step_a, visit_number=2,
            status="IN_PROGRESS",
            training_authorization={'authorized': True, 'missing': [], 'verified': []})
        self._complete(self.step_a)
        held.refresh_from_db()
        mate.refresh_from_db()
        self.assertNotEqual(held.step_id, self.step_a.id)
        self.assertEqual((held.step_id, held.part_status), (mate.step_id, mate.part_status))

    def test_a_part_held_once_staged_releases_into_its_lot(self):
        """Review 2026-11-30: held while READY, released, and nothing moved the lot."""
        Steps.objects.filter(pk=self.batch.pk).update(part_advancement_mode="PER_PART")
        self.batch.refresh_from_db()
        first, second = self._part("HR-11", self.batch), self._part("HR-12", self.batch)
        advance_part_step(first, operator=self.user, skip_gate_check=True)   # staged READY
        first.refresh_from_db()
        self.assertEqual(first.part_status, PartsStatus.READY_FOR_NEXT_STEP)
        self._hold(first)
        advance_part_step(second, operator=self.user, skip_gate_check=True)  # waits on first
        second.refresh_from_db()
        self.assertEqual(second.step_id, self.batch.id)
        self._release(first)
        for p in (first, second):
            p.refresh_from_db()
            self.assertNotEqual(p.step_id, self.batch.id, p.ERP_id)

    def test_rollback_clears_a_hold_and_a_new_hold_releases_cleanly(self):
        from Tracker.services.mes.parts import rollback_part_step
        from Tracker.services.mes.part_status import hold_record
        p = self._part("HR-13", self.step_a)
        advance_part_step(p, operator=self.user, skip_gate_check=True)       # now at Wash
        p.refresh_from_db()
        self._hold(p)
        # A rollback inside its window, needing no approval: the plain correction.
        Steps.objects.filter(pk=self.batch.pk).update(undo_window_minutes=60,
                                                      rollback_requires_approval=False)
        p.refresh_from_db()
        res = rollback_part_step(p, operator=self.user, reason="scanned the wrong unit")
        self.assertTrue(res["success"], res)
        p.refresh_from_db()
        self.assertEqual((p.step_id, p.part_status), (self.step_a.id, PartsStatus.IN_PROGRESS))
        self.assertIsNone(hold_record(p), "a hold the rollback cleared is not a hold")
        self._hold(p)
        self._release(p)
        p.refresh_from_db()
        self.assertEqual((p.step_id, p.part_status), (self.step_a.id, PartsStatus.IN_PROGRESS))

    def test_a_failure_turns_a_hold_into_quarantine(self):
        """Ruling 2026-11-30: quarantine outranks a hold; the disposition decides."""
        from Tracker.models import QualityReports
        from Tracker.services.qms.quality_report import record_quality_report_side_effects
        p = self._part("HR-14", self.step_a)
        self._hold(p)
        report = QualityReports.objects.create(tenant=self.tenant, part=p, step=self.step_a,
                                               status="FAIL", detected_by=self.user)
        record_quality_report_side_effects(report)
        p.refresh_from_db()
        self.assertEqual(p.part_status, PartsStatus.QUARANTINED)

    def test_a_held_unit_refused_by_another_gate_still_says_it_is_held(self):
        from Tracker.models import Substep
        Substep.objects.create(tenant=self.tenant, step=self.step_a, order=0,
                               title="Torque check", is_optional=False)
        p = self._part("HR-15", self.step_a)
        self._hold(p)
        result = self._complete(self.step_a)
        blockers = result.blockers_by_part[str(p.id)]
        self.assertGreater(len(blockers), 1, blockers)
        self.assertIn("is on hold", blockers[-1])

    def test_force_advance_and_skip_gate_movers_are_refused(self):
        from Tracker.services.mes.parts import bulk_increment
        p = self._part("HR-7", self.step_a)
        self._hold(p)
        [r] = bulk_increment(self.tenant.id, [p.id], self.user)
        self.assertEqual((r.ok, r.error), (False, "HR-7 is on hold — release the hold first."))
        p.refresh_from_db()
        with self.assertRaisesRegex(ValueError, "release the hold first"):
            advance_part_step(p, operator=self.user, skip_gate_check=True)
        p.refresh_from_db()
        self.assertEqual((p.step_id, p.part_status), (self.step_a.id, PartsStatus.ON_HOLD))
        self.assertEqual(self._visit(p, self.step_a).status, "IN_PROGRESS")

    def test_release_needs_the_hold_on_record(self):
        from Tracker.services.mes.part_status import correct_status, release_parts
        p = self._part("HR-8", self.step_a)
        Parts.objects.filter(pk=p.pk).update(part_status=PartsStatus.ON_HOLD)   # no record
        [r] = release_parts(self.tenant.id, [p.id], reason="go", user=self.user)
        self.assertEqual((r.ok, r.error), (
            False, "There's no hold on record to release; a lead can correct its status."))
        [r] = correct_status(self.tenant.id, [p.id], PartsStatus.IN_PROGRESS,
                             reason="set on hold by the old status picker", user=self.user)
        self.assertTrue(r.ok, r.error)


class StartingAUnitPutsItInProgressTests(TenantContextMixin, VectorTestCase):
    """Walk 2026-11-30: Start Work left a unit Pending through its whole first step, so
    it read as unstarted to a hold's record, a correction, a quantity split and a
    shortened order. Starting it makes it In Progress, as an advance does."""

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Start", slug="start-ip", tier="PRO")
        self.set_tenant_context(self.tenant)
        self.user = get_user_model().objects.create_user(
            username="st-op", email="st@op.test", password="x", tenant=self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Widget")
        self.process = Processes.objects.create(tenant=self.tenant, name="P-ST",
                                                part_type=self.pt)
        self.step1 = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Op1",
                                          step_type="TASK")
        self.step2 = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Op2",
                                          step_type="TASK")
        ProcessStep.objects.create(process=self.process, step=self.step1, order=1)
        ProcessStep.objects.create(process=self.process, step=self.step2, order=2)
        self.wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id="WO-ST-1", workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=2, process=self.process)
        self.started, self.waiting = (
            Parts.objects.create(tenant=self.tenant, ERP_id=f"ST-{i}", part_type=self.pt,
                                 work_order=self.wo, step=self.step1,
                                 part_status=PartsStatus.PENDING)
            for i in (1, 2))
        for p in (self.started, self.waiting):
            StepExecution.objects.create(tenant=self.tenant, part=p, step=self.step1,
                                         visit_number=1, status="PENDING")
        from Tracker.services.mes.lifecycle import start_execution
        start_execution(StepExecution.objects.get(part=self.started), self.user)
        self.started.refresh_from_db()

    def test_starting_makes_a_pending_unit_in_progress(self):
        from auditlog.models import LogEntry
        self.assertEqual(self.started.part_status, PartsStatus.IN_PROGRESS)
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.part_status, PartsStatus.PENDING)
        self.assertTrue(any(e.changes_dict.get("part_status") ==
                            [PartsStatus.PENDING, PartsStatus.IN_PROGRESS]
                            for e in LogEntry.objects.get_for_object(self.started)))

    def test_a_quantity_split_and_a_shortened_order_leave_a_started_unit(self):
        from Tracker.services.mes.work_order import (
            reduce_work_order_quantity, split_work_order,
        )
        with self.assertRaises(ValueError):   # only one unit is unstarted
            split_work_order(self.wo, "QUANTITY", self.user, "WO-ST-1-A", quantity=2)
        child = split_work_order(self.wo, "QUANTITY", self.user, "WO-ST-1-B", quantity=1)
        self.assertEqual(list(child.parts.values_list("ERP_id", flat=True)), ["ST-2"])
        self.started.refresh_from_db()
        with self.assertRaises(ValueError):   # nothing unstarted left to take off
            reduce_work_order_quantity(self.wo, 0, user=self.user)
        self.started.refresh_from_db()
        self.assertEqual(self.started.part_status, PartsStatus.IN_PROGRESS)

    def test_hold_and_release_of_a_started_unit_gives_it_back_in_progress(self):
        from Tracker.services.mes.part_status import hold_parts, release_parts
        [r] = hold_parts(self.tenant.id, [self.started.id], reason="fixture loose", user=self.user)
        self.assertTrue(r.ok, r.error)
        [r] = release_parts(self.tenant.id, [self.started.id], reason="tightened", user=self.user)
        self.assertTrue(r.ok, r.error)
        self.started.refresh_from_db()
        self.assertEqual(self.started.part_status, PartsStatus.IN_PROGRESS)
