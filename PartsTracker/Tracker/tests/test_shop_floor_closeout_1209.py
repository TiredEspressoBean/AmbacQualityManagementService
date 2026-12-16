"""Shop-floor close-out, 2026-12-09 (batch 16). Each test failed on the code before its
fix. Numbered as the batch:

1. one "live rows" rule: WorkOrder/Parts `.live()`, and a lint for unit selections;
2–3. a threshold lot step's edges (a released held unit; a staged unit's report);
4. a rework split: what it may take, and a split onto the step the unit is at;
5. a unit banked as a core has ended;
6. a refused start doesn't open a visit a unit already finished;
7. a quantity reduction counts a unit as started by the one rule;
8. splitting a held order (user ruling).
"""
import ast
import os

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from Tracker.models import (
    EdgeType, Orders, Parts, PartsStatus, PartTypes, Processes, ProcessStep, RecordEdit,
    StepEdge, StepExecution, Steps, Tenant, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantContextMixin, TenantTestCase, make_disposition

AUTH = {'authorized': True, 'missing': [], 'verified': []}


class _Shop(TenantContextMixin, TestCase):
    slug = "sf16"

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="SF16", slug=self.slug, tier="PRO")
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

    def _at(self, part):
        return Parts.objects.get(pk=part.pk).step.name


# --- 1. live rows ----------------------------------------------------------------------------

class LiveRowsTests(_Shop):
    """1: a deleted (archived) work order held its customer order open, and short-close
    would move units onto one."""

    slug = "sf16-live"

    def test_a_deleted_work_order_doesnt_hold_its_order_open(self):
        from Tracker.services.mes.work_order import cascade_order_status
        order = Orders.objects.create(tenant=self.tenant, name="ORD-L", order_status="IN_PROGRESS")
        done = self._wo("WO-L1", status=WorkOrderStatus.COMPLETED, related_order=order)
        gone = self._wo("WO-L2", related_order=order)
        WorkOrder.objects.filter(pk=gone.pk).update(archived=True)
        cascade_order_status(done)
        order.refresh_from_db()
        self.assertEqual(order.order_status, "COMPLETED")

    def test_short_close_wont_move_a_unit_to_a_deleted_order(self):
        from Tracker.services.mes.work_order import short_close_work_order, short_close_targets
        work = self._step("Work", 1)
        wo = self._wo("WO-L3")
        self._part(wo, "L-1", work, status=PartsStatus.COMPLETED, visit=False)
        open_ = self._part(wo, "L-2", work)
        gone = self._wo("WO-L4")
        WorkOrder.objects.filter(pk=gone.pk).update(archived=True)
        self.assertEqual(short_close_targets(wo)['targets'], [])
        with self.assertRaisesMessage(ValueError, "Choose another work order"):
            short_close_work_order(
                wo, reason="customer cut the order", user=self.user,
                dispositions={str(open_.id): {"action": "MOVE", "target_work_order": str(gone.id)}})


class LiveRowsLintTests(SimpleTestCase):
    """1: a unit or work-order selection in services/mes reads live rows — `.live()` —
    or says why not (`# live-ok: <reason>` on or just above it). Flags a filter/exclude
    by work_order / related_order / step on Parts or WorkOrder that has neither; a lookup
    by id isn't a selection."""

    SELECTING = {"work_order", "work_order_id", "related_order", "related_order_id",
                 "step", "step_id"}
    BY_ID = {"pk", "id", "pk__in", "id__in"}
    ROOTS = {(m, mgr) for m in ("Parts", "WorkOrder") for mgr in ("objects", "unscoped", "all_tenants")}

    @staticmethod
    def _chain(node):
        names = []
        while True:
            if isinstance(node, ast.Call):
                node = node.func
            elif isinstance(node, ast.Attribute):
                names.append(node.attr)
                node = node.value
            elif isinstance(node, ast.Name):
                names.append(node.id)
                break
            else:
                break
        return list(reversed(names))

    # Widened from services/mes (sibling sweep 12/15, B): the same selections in other
    # services, reports, viewsets and models read deleted rows.
    SCANNED = ("services", "reports", "viewsets", "models")

    def test_unit_selections_read_live_rows(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        found, scanned = [], 0
        for dirpath, _, files in os.walk(root):
            rel_dir = os.path.relpath(dirpath, root).split(os.sep)
            if '__pycache__' in dirpath or rel_dir[0] not in self.SCANNED or 'migrations' in rel_dir:
                continue
            for fn in files:
                if not fn.endswith('.py'):
                    continue
                path = os.path.join(dirpath, fn)
                src = open(path, encoding='utf-8').read()
                lines = src.splitlines()
                scanned += 1
                for node in ast.walk(ast.parse(src)):
                    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr in ("filter", "exclude")):
                        continue
                    keys = {k.arg for k in node.keywords if k.arg}
                    if not (keys & self.SELECTING) or keys & self.BY_ID:
                        continue
                    chain = self._chain(node.func.value)
                    rooted = ((len(chain) >= 2 and (chain[0], chain[1]) in self.ROOTS)
                              or "parts" in chain or "related_orders" in chain)
                    if not rooted or "live" in chain:
                        continue
                    near = " ".join(lines[max(0, node.lineno - 4):node.lineno + 1])
                    if "live-ok" in near:
                        continue
                    found.append(f"{os.path.relpath(path, root)}:{node.lineno}")
        self.assertGreater(scanned, 20, "the lint scanned almost nothing — check the walk")
        self.assertFalse(found, "A unit selection without .live() (or a '# live-ok: why' "
                                "comment):\n  " + "\n  ".join(found))


# --- 2–3. a threshold lot step ---------------------------------------------------------------

class ThresholdLotEdgesTests(_Shop):
    """2: a unit held on a threshold lot step, released after its visit finished, was
    stranded — "hasn't been started". 3: a unit staged there read the same."""

    slug = "sf16-thr"

    def _line(self, threshold):
        wash = self._step("Wash", 1, requires_batch_completion=True, pass_threshold=threshold)
        pack = self._step("Pack", 2)
        self._edge(wash, pack)
        return wash, pack

    def test_a_released_held_unit_moves_on(self):
        from Tracker.services.mes.advancement import try_advance_lot
        from Tracker.services.mes.part_status import hold_part, release_part
        wash, _ = self._line(0.5)
        wo = self._wo(n=2)
        held = self._part(wo, "H-1", wash)
        mate = self._part(wo, "H-2", wash)
        hold_part(held, reason="check the seal", user=self.user)
        try_advance_lot(work_order_id=str(wo.id), step_id=str(wash.id),
                        tenant_id=str(self.tenant.id), operator=self.user)
        self.assertEqual((self._at(held), self._at(mate)), ("Wash", "Pack"))
        release_part(Parts.objects.get(pk=held.pk), reason="seal fine", user=self.user)
        self.assertEqual(self._at(held), "Pack")

    def test_the_engine_carries_on_a_unit_released_after_finishing(self):
        # The engine's own branch, as a later event finds such a unit.
        from Tracker.services.mes.advancement import try_advance_lot
        wash, _ = self._line(0.5)
        wo = self._wo(n=1)
        p = self._part(wo, "H-3", wash, visit=False)
        StepExecution.objects.create(tenant=self.tenant, part=p, step=wash, visit_number=1,
                                     status="COMPLETED", training_authorization=AUTH,
                                     exited_at=timezone.now())
        RecordEdit.objects.create(tenant=self.tenant, content_type=ContentType.objects.get_for_model(Parts),
                                  object_id=p.id, field_name="part_status", old_value="ON_HOLD",
                                  new_value="IN_PROGRESS", reason="released", edited_by=self.user)
        result = try_advance_lot(work_order_id=str(wo.id), step_id=str(wash.id),
                                 tenant_id=str(self.tenant.id), operator=self.user)
        self.assertEqual(self._at(p), "Pack", result.blockers_by_part)

    def test_a_staged_unit_is_waiting_not_unstarted(self):
        from Tracker.services.mes.advancement import try_advance_lot
        from Tracker.services.mes.parts import advance_part_step
        wash, _ = self._line(0.8)
        wo = self._wo(n=3)
        staged = self._part(wo, "S-1", wash)
        # Lot-mates not started yet: 1 of 3 ready is under the threshold, so it waits.
        self._part(wo, "S-2", wash, status=PartsStatus.PENDING, visit=False)
        self._part(wo, "S-3", wash, status=PartsStatus.PENDING, visit=False)
        advance_part_step(staged, operator=self.user, skip_gate_check=True)
        self.assertEqual(Parts.objects.get(pk=staged.pk).part_status, PartsStatus.READY_FOR_NEXT_STEP)
        result = try_advance_lot(work_order_id=str(wo.id), step_id=str(wash.id),
                                 tenant_id=str(self.tenant.id), operator=self.user)
        said = " ".join(result.blockers_by_part.get(str(staged.id), []))
        self.assertNotIn("hasn't been started", said)
        self.assertIn("waits for", said)


# --- 4. rework split -------------------------------------------------------------------------

class ReworkSplitTests(_Shop):
    """4: a rework split took a scrapped unit and a quarantined one with its disposition
    open; and a split onto the step the unit was already at left its visit open."""

    slug = "sf16-rw"

    def _rework_process(self, first=None):
        proc = Processes.objects.create(tenant=self.tenant, name="RW", part_type=self.pt,
                                        status="APPROVED")
        if first is None:
            self._step("Strip", 1, process=proc)
        else:
            ProcessStep.objects.create(process=proc, step=first, order=1)
        return proc

    def test_a_unit_that_left_the_work_is_refused(self):
        from Tracker.services.mes.work_order import split_work_order
        work = self._step("Work", 1)
        proc = self._rework_process()
        wo = self._wo(n=2)
        gone = self._part(wo, "R-1", work, status=PartsStatus.SCRAPPED, visit=False)
        self._part(wo, "R-2", work)
        with self.assertRaisesMessage(ValueError, "Scrapped"):
            split_work_order(wo, "REWORK", self.user, "WO-RW1", part_ids=[gone.id],
                             target_process_id=proc.id)

    def test_a_quarantined_unit_with_an_open_disposition_is_refused(self):
        from Tracker.services.mes.work_order import split_work_order
        work = self._step("Work", 1)
        proc = self._rework_process()
        wo = self._wo(n=2)
        q = self._part(wo, "R-3", work, status=PartsStatus.QUARANTINED)
        self._part(wo, "R-4", work)
        make_disposition(tenant=self.tenant, part=q, step=work, disposition_type="REWORK",
                         current_state="OPEN")
        with self.assertRaisesMessage(ValueError, "open disposition"):
            split_work_order(wo, "REWORK", self.user, "WO-RW2", part_ids=[q.id],
                             target_process_id=proc.id)

    def test_a_split_onto_the_step_its_at_still_ends_the_visit(self):
        from Tracker.services.mes.work_order import split_work_order
        work = self._step("Work", 1)
        proc = self._rework_process(first=work)
        wo = self._wo(n=2)
        p = self._part(wo, "R-5", work)
        self._part(wo, "R-6", work)
        split_work_order(wo, "REWORK", self.user, "WO-RW3", part_ids=[p.id],
                         target_process_id=proc.id)
        self.assertIsNone(StepExecution.get_current_execution(Parts.objects.get(pk=p.pk)))


# --- 5. a unit banked as a core --------------------------------------------------------------

class CoreBankedHasEndedTests(_Shop):
    """5: a route ending in the core bank (Steps.terminal_status CORE_BANKED) left the
    unit not ended: its order never completed, and short-close found nothing finished."""

    slug = "sf16-bank"

    def test_the_order_completes(self):
        from Tracker.services.mes.parts import _cascade_work_order_completion_for_subject
        bank = self._step("Bank", 1)
        wo = self._wo(n=2)
        self._part(wo, "B-1", bank, status=PartsStatus.COMPLETED, visit=False)
        self._part(wo, "B-2", bank, status=PartsStatus.CORE_BANKED, visit=False)
        _cascade_work_order_completion_for_subject(wo)
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, WorkOrderStatus.COMPLETED)

    def test_short_close_counts_it_delivered(self):
        from Tracker.services.mes.work_order import short_close_work_order
        work = self._step("Work", 1)
        wo = self._wo(n=2)
        self._part(wo, "B-3", work, status=PartsStatus.CORE_BANKED, visit=False)
        open_ = self._part(wo, "B-4", work)
        short_close_work_order(wo, reason="customer cut the order", user=self.user,
                               dispositions={str(open_.id): {"action": "SCRAP"}})
        wo.refresh_from_db()
        self.assertTrue(wo.short_closed)


# --- 6. a refused start ----------------------------------------------------------------------

class RefusedStartOnAFinishedVisitTests(_Shop):
    """6: a refused start at a step the unit had already finished (staged READY, or held
    after finishing) opened a new PENDING arrival visit there — a second visit it never
    made."""

    slug = "sf16-refuse"

    def _refuse(self, part, step):
        from Tracker.services.mes.start_refusals import _write
        _write({'tenant_id': str(self.tenant.id), 'part_id': str(part.pk), 'step_id': str(step.pk),
                'code': 'training', 'message': 'not qualified', 'at': timezone.now()})

    def _finished(self, status):
        wash = self._step("Wash", 1, requires_batch_completion=True)
        wo = self._wo(n=2)
        p = self._part(wo, "V-1", wash, status=status, visit=False)
        StepExecution.objects.create(tenant=self.tenant, part=p, step=wash, visit_number=1,
                                     status="COMPLETED", training_authorization=AUTH,
                                     exited_at=timezone.now())
        return p, wash

    def test_staged_unit(self):
        p, wash = self._finished(PartsStatus.READY_FOR_NEXT_STEP)
        self._refuse(p, wash)
        self.assertEqual(StepExecution.objects.filter(part=p).count(), 1)

    def test_held_after_finishing(self):
        p, wash = self._finished(PartsStatus.ON_HOLD)
        self._refuse(p, wash)
        self.assertEqual(StepExecution.objects.filter(part=p).count(), 1)

    def test_a_unit_never_visited_still_gets_its_arrival_visit(self):
        work = self._step("Work", 1)
        wo = self._wo(n=1)
        p = self._part(wo, "V-2", work, status=PartsStatus.PENDING, visit=False)
        self._refuse(p, work)
        visit = StepExecution.objects.get(part=p)
        self.assertEqual((visit.status, visit.last_refusal_code), ("PENDING", "training"))


# --- 8. splitting a held order ---------------------------------------------------------------

class SplittingAHeldOrderTests(TenantTestCase):
    """8 (user ruling 2026-12-09): a held work order may be split only by someone who can
    clear its hold, with a reason. The child starts workable; the parent stays held."""

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.grant_tenant_permissions(self.user_a, t, ['clear_workorder_hold'])
        self.operator = get_user_model().objects.create_user(
            username='sf16-op', email='sf16-op@x.test', password='x', tenant=t)
        pt = PartTypes.objects.create(tenant=t, name="Widget", ID_prefix="W")
        proc = Processes.objects.create(tenant=t, name="P", part_type=pt, status="APPROVED")
        self.wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-HELD", quantity=3,
                                           workorder_status=WorkOrderStatus.ON_HOLD, process=proc)
        for i in range(3):
            Parts.objects.create(tenant=t, ERP_id=f"HS-{i}", part_type=pt, work_order=self.wo,
                                 part_status=PartsStatus.PENDING)

    def _split(self, user, notes):
        from Tracker.services.mes.work_order import split_work_order
        return split_work_order(self.wo, "QUANTITY", user, "WO-HELD-A", quantity=2, notes=notes)

    def test_a_hold_clearer_splits_it(self):
        child = self._split(self.user_a, "split off 2 verified good, per CAPA-0123")
        self.wo.refresh_from_db()
        self.assertEqual((child.workorder_status, self.wo.workorder_status),
                         (WorkOrderStatus.PENDING, WorkOrderStatus.ON_HOLD))
        self.assertEqual(child.notes, "split off 2 verified good, per CAPA-0123")
        self.assertEqual(Parts.objects.filter(work_order=child).count(), 2)

    def test_anyone_else_is_refused(self):
        with self.assertRaisesMessage(ValueError, "Only someone who can clear this order's hold can split it."):
            self._split(self.operator, "because")
        self.assertFalse(WorkOrder.objects.filter(ERP_id="WO-HELD-A").exists())

    def test_the_reason_is_required(self):
        with self.assertRaisesMessage(ValueError, "say why it's being split"):
            self._split(self.user_a, "  ")


# --- 7. reduce quantity ----------------------------------------------------------------------

class ReduceQuantityStartedRuleTests(_Shop):
    """7: a unit whose only visit is a refused start's PENDING arrival counted as worked,
    so a quantity reduction couldn't cancel it."""

    slug = "sf16-reduce"

    def test_a_refused_start_isnt_work(self):
        from Tracker.services.mes.work_order import reduce_work_order_quantity
        work = self._step("Work", 1)
        wo = self._wo(n=2)
        for erp in ("Q-1", "Q-2"):
            p = self._part(wo, erp, work, status=PartsStatus.PENDING, visit=False)
            StepExecution.objects.create(tenant=self.tenant, part=p, step=work, visit_number=1,
                                         status="PENDING")
        self.assertEqual(reduce_work_order_quantity(wo, 0, user=self.user), 2)

    def test_a_refused_start_doesnt_block_undoing_a_rework_split(self):
        from Tracker.services.mes.work_order import split_work_order, undo_split
        work = self._step("Work", 1)
        proc = Processes.objects.create(tenant=self.tenant, name="RW", part_type=self.pt,
                                        status="APPROVED")
        strip = self._step("Strip", 1, process=proc)
        wo = self._wo(n=2)
        p = self._part(wo, "Q-3", work)
        self._part(wo, "Q-4", work)
        child = split_work_order(wo, "REWORK", self.user, "WO-Q-RW", part_ids=[p.id],
                                 target_process_id=proc.id)
        StepExecution.objects.create(tenant=self.tenant, part=p, step=strip, visit_number=1,
                                     status="PENDING")
        undo_split(child, self.user)
        self.assertEqual(Parts.objects.get(pk=p.pk).work_order_id, wo.id)
