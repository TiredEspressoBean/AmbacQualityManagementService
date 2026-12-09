"""Shop-floor round-2 re-hunt, 2026-12-08 (batch 15). Each test failed on the code before
its fix. 1–4 are edges of batch 14's fixes; 5–7 older bugs; 8–10 user rulings."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    EdgeType, Parts, PartsStatus, PartTypes, Processes, ProcessStep, StepEdge,
    StepExecution, Steps, Substep, SubstepScope, Tenant, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantContextMixin
from Tracker.tests.test_advancement_engine import (
    AdvancementEngineBase, _build_lot, _complete_substeps_for_part,
)

AUTH = {'authorized': True, 'missing': [], 'verified': []}


class _Shop(TenantContextMixin, TestCase):
    slug = "sf15"

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="SF15", slug=self.slug, tier="PRO")
        self.set_tenant_context(self.tenant)
        self.user = get_user_model().objects.create_user(
            username=f"{self.slug}-lead", email=f"{self.slug}@x.test", password="x",
            tenant=self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Widget", ID_prefix="W")
        self.process = Processes.objects.create(tenant=self.tenant, name="P", part_type=self.pt,
                                                status="APPROVED")

    def _step(self, name, order, process=None, **kw):
        s = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name=name,
                                 step_type=kw.pop("step_type", "TASK"), **kw)
        ProcessStep.objects.create(process=process or self.process, step=s, order=order)
        return s

    def _edge(self, a, b, kind=EdgeType.DEFAULT):
        StepEdge.objects.create(process=self.process, from_step=a, to_step=b, edge_type=kind)

    def _wo(self, erp="WO-1", n=2, status=WorkOrderStatus.IN_PROGRESS, **kw):
        return WorkOrder.objects.create(tenant=self.tenant, ERP_id=erp, quantity=n,
                                        workorder_status=status, process=self.process, **kw)

    def _part(self, wo, erp, step=None, status=PartsStatus.IN_PROGRESS, visit=True):
        p = Parts.objects.create(tenant=self.tenant, ERP_id=erp, part_type=self.pt,
                                 work_order=wo, step=step, part_status=status)
        if visit and step is not None:
            StepExecution.objects.create(tenant=self.tenant, part=p, step=step, visit_number=1,
                                         status="IN_PROGRESS", training_authorization=AUTH)
        return p


# --- edges of batch 14 -----------------------------------------------------------------------

class ForceAdvanceRespectsAHeldOrderTests(_Shop):
    """1: force advance went straight to advance_part_step and moved units on a held
    order. The freeze is in the lowest mover now."""

    slug = "sf15-force"

    def test_refused_on_a_held_order(self):
        from Tracker.services.mes.parts import bulk_increment
        a = self._step("A", 1)
        b = self._step("B", 2)
        self._edge(a, b)
        wo = self._wo(n=1, status=WorkOrderStatus.ON_HOLD)
        p = self._part(wo, "F-1", a)
        [r] = bulk_increment(self.tenant.id, [p.id], self.user)
        self.assertFalse(r.ok)
        self.assertIn("on hold", r.error)
        p.refresh_from_db()
        self.assertEqual(p.step_id, a.id)


class _Escalation(_Shop):
    """A decision step that moves its lot as a unit: pass → Pack, fail → Rework (capped at
    one visit, escalating to MRB Review)."""

    def setUp(self):
        super().setUp()
        self.decide = self._step("Decide", 1, is_decision_point=True, decision_type="MANUAL",
                                 requires_batch_completion=True)
        self.pack = self._step("Pack", 2)
        self.rework = self._step("Rework", 3, step_type="REWORK", max_visits=1)
        self.mrb = self._step("MRB Review", 4)
        self._edge(self.decide, self.pack, EdgeType.DEFAULT)
        self._edge(self.decide, self.rework, EdgeType.ALTERNATE)
        StepEdge.objects.create(process=self.process, from_step=self.rework, to_step=self.mrb,
                                edge_type=EdgeType.ESCALATION)
        self.wo = self._wo(n=2)
        self.good = self._part(self.wo, "E-GOOD", self.decide)
        self.capped = self._part(self.wo, "E-CAP", self.decide)
        StepExecution.objects.create(tenant=self.tenant, part=self.capped, step=self.rework,
                                     visit_number=1, status="COMPLETED", exited_at=timezone.now())

    def _escalated(self, part):
        from Tracker.models import QuarantineDisposition
        return QuarantineDisposition.objects.filter(part=part, escalated_from_step=self.rework).exists()


class EscalationIsPerPartTests(_Escalation):
    """2: the triggering part's escalation was applied to the whole lot — a passing
    lot-mate held at MRB with a "visit cap" decision; and a part escalated when staged
    lost it when a passing one triggered the move."""

    slug = "sf15-esc"

    def test_a_passing_lot_mate_isnt_escalated(self):
        from Tracker.services.mes.parts import advance_part_step
        advance_part_step(self.good, operator=self.user, decision_result="DEFAULT", skip_gate_check=True)
        advance_part_step(self.capped, operator=self.user, decision_result="ALTERNATE", skip_gate_check=True)
        self.good.refresh_from_db()
        self.capped.refresh_from_db()
        self.assertEqual((self.good.step_id, self._escalated(self.good)), (self.pack.id, False))
        self.assertEqual((self.capped.step_id, self._escalated(self.capped)), (self.mrb.id, True))

    def test_an_escalated_part_staged_first_keeps_it(self):
        from Tracker.services.mes.parts import advance_part_step
        advance_part_step(self.capped, operator=self.user, decision_result="ALTERNATE", skip_gate_check=True)
        advance_part_step(self.good, operator=self.user, decision_result="DEFAULT", skip_gate_check=True)
        self.capped.refresh_from_db()
        self.assertEqual((self.capped.step_id, self._escalated(self.capped)), (self.mrb.id, True))
        self.assertFalse(self._escalated(self.good))


class StagedPartMovesByItsRecordedRouteTests(_Shop):
    """3: a staged unit re-offered its move (a lot-mate scrapped) re-decided its route.
    On a MANUAL decision step that refused ("Manual decision required") and it stayed."""

    slug = "sf15-staged"

    def test_moves_by_its_visits_decision(self):
        from Tracker.services.mes.part_status import scrap_part
        from Tracker.services.mes.parts import advance_part_step
        decide = self._step("Decide", 1, is_decision_point=True, decision_type="MANUAL",
                            requires_batch_completion=True)
        pack = self._step("Pack", 2)
        rework = self._step("Rework", 3)
        self._edge(decide, pack, EdgeType.DEFAULT)
        self._edge(decide, rework, EdgeType.ALTERNATE)
        wo = self._wo(n=2)
        staged, bad = self._part(wo, "S-1", decide), self._part(wo, "S-2", decide)
        advance_part_step(staged, operator=self.user, decision_result="ALTERNATE", skip_gate_check=True)
        scrap_part(bad, reason="dropped", user=self.user)
        staged.refresh_from_db()
        self.assertEqual(staged.step_id, rework.id)


class ReleasedVisitIsBoundToTheStepTests(AdvancementEngineBase):
    """4 (plausible, NOT reproduced): a held unit finished its visit, was released, then
    rework-split onto a new routing — could the lot engine read the old step's finished
    visit as done at the new step? It didn't on 7c8d6c51 (this passed there), so nothing
    was changed; the test pins it."""

    def test_the_new_step_still_needs_its_work(self):
        from Tracker.models import ProcessStatus
        from Tracker.services.mes.advancement import try_advance_lot
        from Tracker.services.mes.part_status import hold_parts, release_parts
        from Tracker.services.mes.work_order import split_work_order
        lot = _build_lot(tenant=self.tenant, user=self.user, part_type=self.part_type,
                         num_steps=2, num_parts=2, substeps_per_step=1, wo_erp_id="WO-RB")
        step_a = lot['steps'][0]
        p, mate = lot['parts']
        _complete_substeps_for_part(tenant=self.tenant, user=self.user, part=p,
                                    substeps=lot['substeps_by_step'][0])
        hold_parts(self.tenant.id, [p.id], reason="gauge suspect", user=self.user)
        try_advance_lot(work_order_id=str(lot['wo'].id), step_id=str(step_a.id),
                        tenant_id=str(self.tenant.id), operator=self.user)   # p finishes, held
        release_parts(self.tenant.id, [p.id], reason="gauge checked", user=self.user)
        p.refresh_from_db()
        self.assertEqual(p.step_id, step_a.id, "fixture: the lot moved (its mate isn't done)")
        rework_proc = Processes.objects.create(tenant=self.tenant, name="RW", part_type=self.part_type,
                                               status=ProcessStatus.APPROVED)
        strip = Steps.objects.create(tenant=self.tenant, part_type=self.part_type, name="Strip")
        ProcessStep.objects.create(process=rework_proc, step=strip, order=0)
        Substep.objects.create(tenant=self.tenant, step=strip, order=0, title="Strip it",
                               scope=SubstepScope.SAMPLED)
        child = split_work_order(lot['wo'], "REWORK", self.user, "WO-RB-RW", part_ids=[p.id],
                                 target_process_id=rework_proc.id)
        try_advance_lot(work_order_id=str(child.id), step_id=str(strip.id),
                        tenant_id=str(self.tenant.id), operator=self.user)
        p.refresh_from_db()
        self.assertEqual(p.step_id, strip.id)


# --- older bugs -----------------------------------------------------------------------------

class HoldingAFinishedOrderTests(_Shop):
    """5: a stale page held a completed order; clearing the hold put it back to work."""

    slug = "sf15-hold"

    def test_a_finished_order_isnt_held(self):
        from Tracker.services.mes.work_order import bulk_place_on_hold, place_on_hold
        wo = self._wo(n=1, status=WorkOrderStatus.COMPLETED)
        with self.assertRaisesMessage(ValueError, "nothing to hold"):
            place_on_hold(wo, "MATERIAL", self.user)
        [r] = bulk_place_on_hold(self.tenant.id, [str(wo.id)], "MATERIAL", self.user)
        self.assertFalse(r.ok)
        self.assertIn("nothing to hold", r.error)

    def test_clearing_a_hold_on_an_order_whose_units_all_ended_finishes_it(self):
        from Tracker.services.mes.work_order import clear_hold, place_on_hold
        done = self._step("Done", 1)
        wo = self._wo(n=1)
        self._part(wo, "HF-1", done, status=PartsStatus.COMPLETED, visit=False)
        place_on_hold(wo, "MATERIAL", self.user)
        clear_hold(wo, self.user, notes="x")
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, WorkOrderStatus.COMPLETED)


class QuantitySplitSkipsDeletedUnitsTests(_Shop):
    """6: a QUANTITY split moved deleted (archived) units and counted them."""

    slug = "sf15-qsplit"

    def test_only_live_units_move(self):
        from Tracker.services.mes.work_order import split_work_order
        work = self._step("Work", 1)
        wo = self._wo(n=3)
        units = [self._part(wo, f"Q-{i}", work, status=PartsStatus.PENDING, visit=False) for i in range(3)]
        Parts.objects.filter(pk=units[0].pk).update(archived=True)
        child = split_work_order(wo, "QUANTITY", self.user, "WO-1-Q", quantity=2)
        self.assertEqual(set(Parts.objects.filter(work_order=child).values_list('archived', flat=True)),
                         {False})
        with self.assertRaises(ValueError):
            split_work_order(wo, "QUANTITY", self.user, "WO-1-Q2", quantity=1)


class BypassedLotStepTests(_Shop):
    """7: a lot step with QA sign-off, each unit released by an approved bypass: the lot's
    own check re-asked for sign-off without the bypasses, and the lot stranded."""

    slug = "sf15-bypass"

    def test_the_lot_moves(self):
        from Tracker.models import OverrideStatus, StepOverride
        from Tracker.services.mes.parts import advance_part_step
        from Tracker.services.mes.step_gates import set_gates_from_flags
        signed = self._step("Sign-off", 1, requires_batch_completion=True)
        set_gates_from_flags(signed, requires_qa_signoff=True)
        signed.refresh_from_db()
        after = self._step("Pack", 2)
        self._edge(signed, after)
        wo = self._wo(n=2)
        parts = [self._part(wo, f"BY-{i}", signed) for i in range(2)]
        for p in parts:
            StepOverride.objects.create(
                tenant=self.tenant, step_execution=StepExecution.get_current_execution(p),
                block_type="QA_SIGNOFF", requested_by=self.user, reason="QA out sick",
                approved_by=self.user, approved_at=timezone.now(), status=OverrideStatus.APPROVED)
        for p in parts:
            advance_part_step(p, operator=self.user)
        for p in parts:
            p.refresh_from_db()
        self.assertEqual([p.step_id for p in parts], [after.id] * 2)


# --- rulings --------------------------------------------------------------------------------

class BatchThresholdTests(_Shop):
    """8 (user ruling): a lot step's pass threshold works — at 80%, the ready units move
    on; the rest follow when they finish. It never did: any unit still pending held all."""

    slug = "sf15-threshold"

    def test_eight_of_ten_move_then_the_last_two(self):
        from Tracker.services.mes.parts import advance_part_step
        wash = self._step("Wash", 1, requires_batch_completion=True, pass_threshold=0.8)
        after = self._step("Pack", 2)
        self._edge(wash, after)
        wo = self._wo(n=10)
        units = [self._part(wo, f"T-{i}", wash) for i in range(10)]
        for p in units[:8]:
            advance_part_step(p, operator=self.user, skip_gate_check=True)
        at = lambda: sorted(Parts.objects.get(pk=p.pk).step.name for p in units)  # noqa: E731
        self.assertEqual(at(), ["Pack"] * 8 + ["Wash"] * 2)
        for p in units[8:]:
            advance_part_step(Parts.objects.get(pk=p.pk), operator=self.user, skip_gate_check=True)
        self.assertEqual(at(), ["Pack"] * 10)


class CancelledOrderEndsUnstartedUnitsTests(_Shop):
    """9 (user ruling): cancelling an order cancels its units never started; units in
    work stay, named so they aren't stranded."""

    slug = "sf15-cancel"

    def test_unstarted_cancelled_started_named(self):
        from Tracker.services.mes.work_order import cancel_work_order
        work = self._step("Work", 1)
        wo = self._wo(n=2)
        fresh = self._part(wo, "C-NEW", work, status=PartsStatus.PENDING, visit=False)
        StepExecution.objects.create(tenant=self.tenant, part=fresh, step=work, visit_number=1,
                                     status="PENDING")
        busy = self._part(wo, "C-BUSY", work)
        cancel_work_order(wo, user=self.user)
        fresh.refresh_from_db()
        busy.refresh_from_db()
        self.assertEqual((fresh.part_status, busy.part_status),
                         (PartsStatus.CANCELLED, PartsStatus.IN_PROGRESS))
        self.assertIsNone(StepExecution.get_current_execution(fresh))
        self.assertEqual(wo.units_in_work, ["C-BUSY"])


class SerialsAreUniqueAcrossTheTenantTests(_Shop):
    """10 (user ruling): Add Parts after a split recreated serials the split had moved."""

    slug = "sf15-serial"

    def test_add_parts_after_a_split_makes_new_serials(self):
        from Tracker.services.mes.work_order import create_parts_batch, split_work_order
        work = self._step("Work", 1)
        wo = self._wo(erp="WO-S", n=2, status=WorkOrderStatus.PENDING)
        first = create_parts_batch(wo, self.pt, work, quantity=2)
        split_work_order(wo, "OPERATION", self.user, "WO-S-B", part_ids=[first[1].id])
        create_parts_batch(wo, self.pt, work, quantity=2)
        serials = list(Parts.objects.filter(tenant=self.tenant).values_list('ERP_id', flat=True))
        self.assertEqual(len(serials), len(set(serials)), sorted(serials))
        self.assertEqual(Parts.objects.filter(work_order=wo).count(), 2)
