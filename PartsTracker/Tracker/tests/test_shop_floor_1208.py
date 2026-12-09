"""Shop-floor measuring hunt, 2026-12-08 (batch 14). Each test failed on the code before
its fix. Letters H–P were proven in huntproof3; E, F, G and the confirmed items with
them. Grouped by the rule that fixed them:

A. a unit leaves the work one way (part_status.end_unit);
B. one rule freezes movement and each part follows its own visit;
C. rows are found by id whichever form the id comes in (core/ids.by_id).
"""
import ast
import os
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from Tracker.models import (
    EdgeType, Parts, PartsStatus, PartTypes, Processes, ProcessStep, StepEdge,
    StepExecution, Steps, Tenant, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantContextMixin, make_disposition
from Tracker.tests.test_advancement_engine import (
    AdvancementEngineBase, _build_lot, _complete_substeps_for_part,
)

AUTH = {'authorized': True, 'missing': [], 'verified': []}


class _Shop(TenantContextMixin, TestCase):
    slug = "sf14"

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="SF14", slug=self.slug, tier="PRO")
        self.set_tenant_context(self.tenant)
        self.user = get_user_model().objects.create_user(
            username=f"{self.slug}-lead", email=f"{self.slug}@x.test", password="x",
            tenant=self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Widget")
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


# --- A: a unit leaves the work one way ------------------------------------------------------

class I_ReworkSplitPlacesTheUnitTests(_Shop):
    """I: a REWORK split reset its units to no step with their old visit open; nothing
    in the app ever places a unit with no step. They start the rework routing at its
    first step, as a new order's units do."""

    slug = "sf14-i"

    def test_placed_at_the_rework_routings_first_step(self):
        from Tracker.services.mes.work_order import split_work_order
        work = self._step("Work", 1)
        rework_proc = Processes.objects.create(tenant=self.tenant, name="RW", part_type=self.pt,
                                               status="APPROVED")
        strip = self._step("Strip", 1, process=rework_proc)
        wo = self._wo(n=2)
        p = self._part(wo, "I-1", work)
        self._part(wo, "I-2", work)
        split_work_order(wo, "REWORK", self.user, "WO-1-RW", part_ids=[p.id],
                         target_process_id=rework_proc.id)
        p.refresh_from_db()
        self.assertEqual((p.step_id, p.part_status), (strip.id, PartsStatus.PENDING))
        self.assertIsNone(StepExecution.get_current_execution(p))

    def test_an_untouched_rework_split_can_still_be_undone(self):
        from Tracker.services.mes.work_order import split_work_order, undo_split
        work = self._step("Work", 1)
        rework_proc = Processes.objects.create(tenant=self.tenant, name="RW2", part_type=self.pt,
                                               status="APPROVED")
        self._step("Strip", 1, process=rework_proc)
        wo = self._wo(n=2)
        p = self._part(wo, "I-3", work)
        self._part(wo, "I-4", work)
        child = split_work_order(wo, "REWORK", self.user, "WO-1-RW2", part_ids=[p.id],
                                 target_process_id=rework_proc.id)
        undo_split(child, self.user)
        p.refresh_from_db()
        self.assertEqual((p.work_order_id, p.step_id), (wo.id, work.id))


class K_ArchivedPartDoesntBlockCompletionTests(_Shop):
    """K: a deleted (archived) unit never ended blocked its order completing."""

    slug = "sf14-k"

    def test_the_order_completes(self):
        from Tracker.services.mes.parts import _cascade_work_order_completion_for_subject
        done = self._step("Done", 1)
        wo = self._wo(n=2)
        self._part(wo, "K-1", done, status=PartsStatus.COMPLETED, visit=False)
        gone = self._part(wo, "K-2", done)
        Parts.objects.filter(pk=gone.pk).update(archived=True)
        _cascade_work_order_completion_for_subject(wo)
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, WorkOrderStatus.COMPLETED)


class M_ShortCloseRespectsAnOpenDispositionTests(_Shop):
    """M: short-close scrapped a unit in rework with its disposition left open."""

    slug = "sf14-m"

    def test_a_unit_in_rework_isnt_scrapped_here(self):
        from Tracker.services.mes.work_order import short_close_work_order
        work = self._step("Work", 1)
        wo = self._wo(n=2)
        self._part(wo, "M-1", work, status=PartsStatus.COMPLETED, visit=False)
        rw = self._part(wo, "M-2", work, status=PartsStatus.REWORK_NEEDED)
        make_disposition(tenant=self.tenant, part=rw, step=work, disposition_type="REWORK",
                         current_state="IN_PROGRESS")
        with self.assertRaisesMessage(ValueError, "open disposition"):
            short_close_work_order(wo, reason="customer cut the order", user=self.user,
                                   dispositions={str(rw.id): {"action": "SCRAP"}})
        rw.refresh_from_db()
        self.assertEqual(rw.part_status, PartsStatus.REWORK_NEEDED)

    def test_a_scrapped_units_visit_ends(self):
        from Tracker.services.mes.work_order import short_close_work_order
        work = self._step("Work", 1)
        wo = self._wo(n=2)
        self._part(wo, "M-3", work, status=PartsStatus.COMPLETED, visit=False)
        open_ = self._part(wo, "M-4", work)
        short_close_work_order(wo, reason="customer cut the order", user=self.user,
                               dispositions={str(open_.id): {"action": "SCRAP"}})
        self.assertIsNone(StepExecution.get_current_execution(open_))


class N_NothingBuiltIsCancelledTests(_Shop):
    """N (user ruling): units all SCRAPPED or CANCELLED, none built — CANCELLED."""

    slug = "sf14-n"

    def test_scrapped_and_cancelled_is_cancelled(self):
        from Tracker.services.mes.parts import _cascade_work_order_completion_for_subject
        work = self._step("Work", 1)
        wo = self._wo(n=2)
        self._part(wo, "N-1", work, status=PartsStatus.SCRAPPED, visit=False)
        self._part(wo, "N-2", work, status=PartsStatus.CANCELLED, visit=False)
        _cascade_work_order_completion_for_subject(wo)
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, WorkOrderStatus.CANCELLED)


class UnitLeavingOffersItsLotTests(_Shop):
    """A scrapped unit was the one its staged lot was waiting on: the lot stayed staged."""

    slug = "sf14-lot"

    def test_staged_lot_mates_move_on(self):
        from Tracker.services.mes.part_status import scrap_part
        from Tracker.services.mes.parts import advance_part_step
        wash = self._step("Wash", 1, requires_batch_completion=True)
        after = self._step("Pack", 2)
        self._edge(wash, after)
        wo = self._wo(n=2)
        ready, bad = self._part(wo, "LT-1", wash), self._part(wo, "LT-2", wash)
        self.assertEqual(advance_part_step(ready, operator=self.user, skip_gate_check=True),
                         "marked_ready")
        scrap_part(bad, reason="dropped", user=self.user)
        ready.refresh_from_db()
        self.assertEqual(ready.step_id, after.id)


class SmallerOrderCompletesTests(_Shop):
    """Reducing a work order's quantity cancelled its unstarted units, and never checked
    whether the rest had finished."""

    slug = "sf14-reduce"

    def test_the_order_completes(self):
        from Tracker.services.mes.work_order import reduce_work_order_quantity
        done = self._step("Done", 1)
        wo = self._wo(n=2)
        self._part(wo, "RQ-1", done, status=PartsStatus.COMPLETED, visit=False)
        self._part(wo, "RQ-2", done, status=PartsStatus.PENDING, visit=False)
        reduce_work_order_quantity(wo, 1, user=self.user)
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, WorkOrderStatus.COMPLETED)


# --- B: one way to move a part on ----------------------------------------------------------

class J_BatchSweepRoutesEachPartTests(_Shop):
    """J: a decision step that moves its lot as a unit sent every part where the last
    one's decision went."""

    slug = "sf14-j"

    def test_each_part_goes_its_own_way(self):
        from Tracker.services.mes.parts import advance_part_step
        decide = self._step("Decide", 1, is_decision_point=True, decision_type="MANUAL",
                            requires_batch_completion=True)
        good = self._step("Pack", 2)
        bad = self._step("Rework", 3)
        self._edge(decide, good, EdgeType.DEFAULT)
        self._edge(decide, bad, EdgeType.ALTERNATE)
        wo = self._wo(n=2)
        a, b = self._part(wo, "J-A", decide), self._part(wo, "J-B", decide)
        advance_part_step(a, operator=self.user, decision_result="DEFAULT", skip_gate_check=True)
        advance_part_step(b, operator=self.user, decision_result="ALTERNATE", skip_gate_check=True)
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual((a.step.name, b.step.name), ("Pack", "Rework"))


class L_SplitPartAtABatchStepTests(AdvancementEngineBase):
    """L: a split part done at a lot-moves-together step waited on a lot it no longer
    belongs to, and was reported moved. It moves on its own, as split parts do."""

    def test_a_split_part_moves_on_its_own_and_says_so(self):
        from Tracker.services.mes.advancement import try_advance_lot
        lot = _build_lot(tenant=self.tenant, user=self.user, part_type=self.part_type,
                         num_steps=2, num_parts=2, substeps_per_step=1, wo_erp_id="WO-L14")
        step_a, step_b = lot['steps']
        Steps.objects.filter(pk=step_a.pk).update(requires_batch_completion=True)
        solo, mate = lot['parts']
        Parts.objects.filter(pk=solo.pk).update(split_from_lot=True)
        solo.refresh_from_db()
        _complete_substeps_for_part(tenant=self.tenant, user=self.user, part=solo,
                                    substeps=lot['substeps_by_step'][0])
        result = try_advance_lot(work_order_id=str(lot['wo'].id), step_id=str(step_a.id),
                                 tenant_id=str(self.tenant.id), operator=self.user)
        solo.refresh_from_db()
        mate.refresh_from_db()
        self.assertEqual((solo.step_id, mate.step_id), (step_b.id, step_a.id))
        self.assertIn(str(solo.id), result.split_parts_advanced)


class O_ReleaseRespectsAHeldOrderTests(_Shop):
    """O: releasing a held unit whose visit finished moved it on while its order was on
    hold. Refused until the order's hold clears; then it moves on as before."""

    slug = "sf14-o"

    def test_refused_while_the_order_is_held_then_moves(self):
        from Tracker.services.mes.advancement import try_advance_lot
        from Tracker.services.mes.part_status import hold_parts, release_parts
        a = self._step("A", 1, part_advancement_mode="PER_PART")
        b = self._step("B", 2)
        self._edge(a, b)
        wo = self._wo(n=1)
        p = self._part(wo, "O-1", a)
        hold_parts(self.tenant.id, [p.id], reason="gauge suspect", user=self.user)
        try_advance_lot(work_order_id=str(wo.id), step_id=str(a.id),
                        tenant_id=str(self.tenant.id), operator=self.user)
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.ON_HOLD)
        [r] = release_parts(self.tenant.id, [p.id], reason="gauge checked", user=self.user)
        self.assertFalse(r.ok)
        self.assertIn("clear the order's hold first", r.error)
        p.refresh_from_db()
        self.assertEqual((p.step.name, p.part_status), ("A", PartsStatus.ON_HOLD))
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.IN_PROGRESS)
        [r] = release_parts(self.tenant.id, [p.id], reason="gauge checked", user=self.user)
        self.assertTrue(r.ok, r.error)
        p.refresh_from_db()
        self.assertEqual(p.step.name, "B")


class P_BatchReworkStepTests(_Shop):
    """P: units in rework at a rework step that moves its lot as a unit never moved."""

    slug = "sf14-p"

    def test_finished_rework_moves_on_and_clears(self):
        from Tracker.services.mes.parts import advance_part_step
        rework = self._step("Rework", 1, step_type="REWORK", requires_batch_completion=True)
        after = self._step("Re-inspect", 2)
        self._edge(rework, after)
        wo = self._wo(n=2)
        a = self._part(wo, "P-A", rework, status=PartsStatus.REWORK_IN_PROGRESS)
        b = self._part(wo, "P-B", rework, status=PartsStatus.REWORK_IN_PROGRESS)
        for p in (a, b):
            advance_part_step(p, operator=self.user, skip_gate_check=True)
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual([(p.step.name, p.part_status) for p in (a, b)],
                         [("Re-inspect", PartsStatus.IN_PROGRESS)] * 2)


# --- sampling, release, good quantity, started ----------------------------------------------

class H_SamplingIsPerVisitTests(_Shop):
    """H (user ruling): the step-level sample is per visit."""

    slug = "sf14-h"

    def test_a_second_visit_needs_its_own_sample(self):
        from Tracker.models import QualityReports
        from Tracker.services.mes.gates import GateCode, release_blockers
        inspect = self._step("Inspect", 1, sampling_required=True, max_visits=3)
        wo = self._wo(n=1)
        p = self._part(wo, "H-1", inspect)
        Parts.objects.filter(pk=p.pk).update(requires_sampling=True)
        p.refresh_from_db()
        v1 = StepExecution.objects.get(part=p, step=inspect)
        QualityReports.objects.create(tenant=self.tenant, part=p, step=inspect, status="PASS",
                                      detected_by=self.user)
        StepExecution.objects.filter(pk=v1.pk).update(status="COMPLETED", exited_at=timezone.now())
        v2 = StepExecution.objects.create(tenant=self.tenant, part=p, step=inspect, visit_number=2,
                                          status="IN_PROGRESS", training_authorization=AUTH,
                                          entered_at=timezone.now() + timedelta(seconds=1))
        self.assertIn(GateCode.SAMPLING_REQUIRED, [b.code for b in release_blockers(inspect, v2, wo)])
        QualityReports.objects.create(tenant=self.tenant, part=p, step=inspect, status="PASS",
                                      detected_by=self.user, step_execution=v2)
        self.assertNotIn(GateCode.SAMPLING_REQUIRED,
                         [b.code for b in release_blockers(inspect, v2, wo)])


class G_ReleaseIgnoresDeletedUnitsTests(_Shop):
    """G: a deleted unit counted as open work for the release check."""

    slug = "sf14-g"

    def test_only_deleted_units_is_no_units(self):
        from Tracker.services.mes.release import evaluate_release
        work = self._step("Work", 1)
        wo = self._wo(n=1, status=WorkOrderStatus.PENDING)
        gone = self._part(wo, "G-1", work, status=PartsStatus.PENDING, visit=False)
        Parts.objects.filter(pk=gone.pk).update(archived=True)
        self.assertIn("no_units", [b['code'] for b in evaluate_release(wo).blockers])


class E_ShortCloseGivesBackGoodUnitsTests(_Shop):
    """E: short-close gave the order line back the units STARTED but not built — a yield
    gross-up's extra starts too — not the good units still owed."""

    slug = "sf14-e"

    def test_the_give_back_is_good_units_owed(self):
        from datetime import date
        from Tracker.models import OrderLine, Orders
        from Tracker.services.mes.work_order import short_close_work_order
        work = self._step("Work", 1)
        order = Orders.objects.create(tenant=self.tenant, name="ORD-E", order_status="PENDING")
        line = OrderLine.objects.create(tenant=self.tenant, order=order, line_number=1,
                                        part_type=self.pt, quantity=10,
                                        due_date=date.today() + timedelta(days=30))
        wo = self._wo(n=12, target_good_quantity=10, order_line=line, related_order=order)
        for i in range(8):
            self._part(wo, f"E-{i}", work, status=PartsStatus.COMPLETED, visit=False)
        open_ = [self._part(wo, f"E-{i}", work) for i in range(8, 12)]
        short_close_work_order(wo, reason="customer cut the order", user=self.user,
                               dispositions={str(p.id): {"action": "SCRAP"} for p in open_},
                               return_shortfall=True)
        wo.refresh_from_db()
        self.assertEqual(wo.short_close_returned_quantity, 2)


class F_StartedMeansAVisitStartedTests(_Shop):
    """F: a refused start's PENDING arrival visit counted as work begun, so clearing a
    hold put an unstarted order In progress."""

    slug = "sf14-f"

    def test_clearing_a_hold_on_an_unstarted_order_leaves_it_pending(self):
        from Tracker.services.mes.work_order import clear_hold, place_on_hold
        work = self._step("Work", 1)
        wo = self._wo(n=1, status=WorkOrderStatus.PENDING)
        p = self._part(wo, "F-1", work, status=PartsStatus.PENDING, visit=False)
        StepExecution.objects.create(tenant=self.tenant, part=p, step=work, visit_number=1,
                                     status="PENDING")
        place_on_hold(wo, "MATERIAL", self.user)
        clear_hold(wo, self.user, notes="material in")
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, WorkOrderStatus.PENDING)


# --- C: rows by id ------------------------------------------------------------------------

class IdMapTests(SimpleTestCase):

    def test_found_by_uuid_or_string(self):
        import uuid
        from Tracker.services.core.ids import by_id

        class Row:
            def __init__(self):
                self.pk = uuid.uuid4()

        r = Row()
        m = by_id([r])
        self.assertIs(m.get(r.pk), r)
        self.assertIs(m.get(str(r.pk)), r)
        self.assertIn(str(r.pk), m)
        self.assertIs(m[r.pk], r)


class IdMapLintTests(SimpleTestCase):
    """A function taking `*_ids` (request or JSON ids, strings) mustn't look rows up in a
    map keyed by `row.id` (a UUID): the Control Center's bulk hold read every row "not
    found". Use core.ids.by_id. A map whose keys and lookups are both database UUIDs is
    listed with why."""

    ALLOWED = {
        "services/training.py:training_due": "keyed and read by TrainingType ids from the database",
        "services/change_control/temporary.py:put_in_force": "read by wo.process_id (a UUID)",
        "services/qms/ncr.py:decide_ncr": "a de-duplication by pk, not a lookup",
        "services/scheduling/diagnostics.py:_lapsing_in_horizon": "read by equipment ids from the database",
        "services/scheduling/preflight.py:_holder_notes": "read by user ids from the database",
    }

    def test_no_uuid_keyed_map_in_a_function_taking_request_ids(self):
        # Normalised: "tests/.." kept "tests" in every path and the skip below skipped all.
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        found, scanned = [], 0
        for top in ("services", "viewsets", "serializers", "reports"):
            for dirpath, _, files in os.walk(os.path.join(root, top)):
                rel_dir = os.path.relpath(dirpath, root)
                if '__pycache__' in rel_dir or 'tests' in rel_dir.split(os.sep):
                    continue
                for fn in files:
                    if not fn.endswith('.py'):
                        continue
                    path = os.path.join(dirpath, fn)
                    rel = os.path.relpath(path, root).replace(os.sep, '/')
                    tree = ast.parse(open(path, encoding='utf-8').read())
                    for func in ast.walk(tree):
                        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            continue
                        args = [a.arg for a in func.args.args + func.args.kwonlyargs]
                        if not any(a.endswith('_ids') for a in args):
                            continue
                        scanned += 1
                        for node in ast.walk(func):
                            if (isinstance(node, ast.DictComp) and isinstance(node.key, ast.Attribute)
                                    and node.key.attr in ('id', 'pk')
                                    and isinstance(node.key.value, ast.Name)
                                    and isinstance(node.value, ast.Name)
                                    and node.key.value.id == node.value.id
                                    and f"{rel}:{func.name}" not in self.ALLOWED):
                                found.append(f"{rel}:{node.lineno} in {func.name}")
        self.assertGreater(scanned, 20, "the lint scanned almost nothing — check the walk")
        self.assertFalse(found, "A UUID-keyed row map in a function taking request ids; use "
                                "Tracker.services.core.ids.by_id:\n  " + "\n  ".join(found))
