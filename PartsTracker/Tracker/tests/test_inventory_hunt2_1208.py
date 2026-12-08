"""Inventory capture re-hunt 2026-12-08 (batch 10): each test reproduces one finding and
failed on the code before its fix. Letters are the re-hunt's (proven in huntproof2); the
rest were confirmed without a separate proof. Grouped by the rule that fixed them:

1. a count reads the system at the moment each line is counted;
2. a split carries over what the lot IS, by one deliberate list;
3. the pick plan and the draw choose lots from one source.
"""
from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from Tracker.tests.base import TenantContextMixin
from Tracker.tests.test_advancement_engine import (
    AdvancementEngineBase, _build_lot, _complete_substeps_for_part,
)
from Tracker.tests.test_inventory_hunt_1208 import _CountFixture, _StagingFixture
from Tracker.tests.test_supply_hunt1_1110 import _ConsumptionFixture, _SupplyFixture


def _reasons(count):
    from Tracker.services.mes import cycle_count as cc
    return {f"{v['kind']}:{v['id']}": "NOT_BOOKED" for v in cc.variances(count)
            if not v["left_alone"]}


# --- rule 1: counts ---------------------------------------------------------------------

class D_DrawBeforeCountingTests(_CountFixture):
    """D: a listed lot, snapshot 100; 10 drawn after the count started but before the
    counter reached it; the counter sees 90, which is what's there. Applied 90 − 10 = 80,
    and the key sheet asked Glovia for −10."""

    def _run(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.material_lot import adjust_quantity
        lot = self._lot("D-1", qty="100", where="Rack D")
        c = cc.start_count(self.tenant, self.user, location="Rack D")
        adjust_quantity(lot, new_quantity=Decimal(90), reason="drawn for a job", user=self.user)
        cc.record_count(c, [{"kind": "LOT", "id": str(lot.id), "counted": 90}])
        cc.submit_count(c, self.user)
        return lot, c

    def test_apply_leaves_what_is_on_the_shelf(self):
        from Tracker.services.mes import cycle_count as cc
        lot, c = self._run()
        cc.apply_count(c, self.user, note="real", reasons=_reasons(c))
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(90))

    def test_the_key_sheet_has_no_difference_for_it(self):
        from Tracker.services.mes import cycle_count as cc
        lot, c = self._run()
        self.assertEqual([v for v in cc.variances(c) if v["id"] == str(lot.id)], [])

    def test_a_draw_after_counting_is_kept(self):
        """The other side of the same formula (#8's case, for a listed lot): counted 95
        of 100, then 10 drawn — what's left is 85, not 95."""
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.material_lot import adjust_quantity
        lot = self._lot("D-2", qty="100", where="Rack D2")
        c = cc.start_count(self.tenant, self.user, location="Rack D2")
        cc.record_count(c, [{"kind": "LOT", "id": str(lot.id), "counted": 95}])
        adjust_quantity(lot, new_quantity=Decimal(90), reason="drawn for a job", user=self.user)
        cc.submit_count(c, self.user)
        cc.apply_count(c, self.user, note="real", reasons=_reasons(c))
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(85))


class G_StatusChangedWhileOpenTests(_CountFixture):
    """G: a listed lot's status changed after it was counted. The whole apply raised, and
    the count's other lines with it."""

    def _count_with(self, counted, change):
        from Tracker.services.mes import cycle_count as cc
        lot = self._lot("G-1", qty="100", where="Rack G")
        other = self._lot("G-2", qty="50", where="Rack G")
        c = cc.start_count(self.tenant, self.user, location="Rack G")
        cc.record_count(c, [{"kind": "LOT", "id": str(lot.id), "counted": counted},
                            {"kind": "LOT", "id": str(other.id), "counted": 45}])
        change(lot)
        cc.submit_count(c, self.user)
        return lot, other, c

    def _apply_leaves_it_alone(self, lot, other, c):
        from Tracker.services.mes import cycle_count as cc
        lot.refresh_from_db()
        before = lot.quantity_remaining
        cc.apply_count(c, self.user, note="real", reasons=_reasons(c))
        other.refresh_from_db()
        self.assertEqual(other.quantity_remaining, Decimal(45))
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, before)
        c.refresh_from_db()
        line = next(l for l in c.lines if l["id"] == str(lot.id))
        self.assertTrue(line["status_changed"])

    def test_drawn_to_consumed(self):
        from Tracker.services.mes.material_lot import adjust_quantity
        self._apply_leaves_it_alone(*self._count_with(
            105, lambda lot: adjust_quantity(lot, new_quantity=Decimal(0),
                                             reason="drawn for a job", user=self.user)))

    def test_held_and_counted_to_zero(self):
        from Tracker.services.qms import lot_holds
        lot, other, c = self._count_with(0, lambda lot: lot_holds.hold(lot, "MANUAL"))
        lot.refresh_from_db()
        self.assertEqual(lot.status, "QUARANTINE", "fixture: the hold didn't quarantine it")
        self._apply_leaves_it_alone(lot, other, c)

    def test_rejected(self):
        from Tracker.models import MaterialLot

        def reject(lot):
            MaterialLot.objects.filter(pk=lot.pk).update(status="REJECTED")
        self._apply_leaves_it_alone(*self._count_with(90, reject))


class I_MovedLineScoringTests(_CountFixture):
    """I: a line left alone because its lot moved still needed a reason, and was scored
    as a miss."""

    def _moved(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import move_lot, seed_location
        lot = self._lot("I-1", qty="100", where="Rack I")
        seed_location(self.tenant, "Rack I2")
        c = cc.start_count(self.tenant, self.user, location="Rack I")
        cc.record_count(c, [{"kind": "LOT", "id": str(lot.id), "counted": 0}])
        move_lot(lot, to="Rack I2", user=self.user, reason="needed on line 2")
        cc.submit_count(c, self.user)
        return lot, c

    def test_no_reason_is_asked_for_a_line_left_alone(self):
        from Tracker.services.mes import cycle_count as cc
        lot, c = self._moved()
        cc.apply_count(c, self.user, note="", reasons={})
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(100))

    def test_a_line_left_alone_isnt_scored(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.count_cadence import accuracy
        lot, c = self._moved()
        cc.apply_count(c, self.user, note="real", reasons=_reasons(c))
        acc = accuracy(self.tenant)
        self.assertEqual({k: v["counted"] for k, v in acc.items() if k != "by_reason"},
                         {"A": 0, "B": 0, "C": 0})


class O_FoundLotDifferenceTests(_CountFixture):
    """O: a lot received into the bin after the count started, recorded there and
    counted right, read 'Found +5'."""

    def test_a_correctly_recorded_late_arrival_is_no_difference(self):
        from Tracker.services.mes import cycle_count as cc
        self._lot("O-HOME", qty="5", where="Rack O")
        c = cc.start_count(self.tenant, self.user, location="Rack O")
        late = self._lot("O-LATE", qty="5", where="Rack O")
        cc.record_count(c, [{"kind": "LOT", "id": str(late.id), "counted": 5}])
        cc.submit_count(c, self.user)
        self.assertEqual([v for v in cc.variances(c) if v["id"] == str(late.id)], [])

    def test_a_misplaced_lot_is_still_found_and_moved(self):
        """The rule doesn't hide a real find: recorded elsewhere, it's moved here, its
        quantity corrected by the difference from what was recorded."""
        from Tracker.services.mes import cycle_count as cc
        self._lot("O-HOME2", qty="5", where="Rack O2")
        stray = self._lot("O-STRAY", qty="20", where="Rack Elsewhere")
        c = cc.start_count(self.tenant, self.user, location="Rack O2")
        cc.record_count(c, [{"kind": "LOT", "id": str(stray.id), "counted": 18}])
        cc.submit_count(c, self.user)
        [v] = [v for v in cc.variances(c) if v["id"] == str(stray.id)]
        self.assertEqual((v["variance"], v["difference"]), ("FOUND_HERE", -2.0))
        cc.apply_count(c, self.user, note="real", reasons=_reasons(c))
        stray.refresh_from_db()
        self.assertEqual((stray.location.name, stray.quantity_remaining), ("Rack O2", Decimal(18)))


class FoundUnitMustBeInStockTests(_CountFixture):
    """A found unit was taken in any status — a scrapped one too (the found-lot rule, #9,
    for units)."""

    def test_a_scrapped_unit_is_refused_when_scanned(self):
        from Tracker.models import Parts, PartTypes
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import seed_location
        pt = PartTypes.objects.create(tenant=self.tenant, name="Nozzle")
        gone = Parts.objects.create(tenant=self.tenant, ERP_id="NZ-GONE", part_type=pt,
                                    location=seed_location(self.tenant, "Scrap cage"),
                                    part_status="SCRAPPED")
        self._lot("U-HOME", qty="5", where="Rack U")
        c = cc.start_count(self.tenant, self.user, location="Rack U")
        with self.assertRaisesMessage(ValueError, "can't take it"):
            cc.record_count(c, [{"kind": "PART", "id": str(gone.id), "counted": 1}])


# --- rule 2: a split carries over what the lot is -----------------------------------------

class SplitCarryOverListTests(TestCase):
    """Every MaterialLot field is carried by a split or left out on purpose."""

    def test_every_field_is_in_one_list(self):
        from Tracker.models import MaterialLot
        from Tracker.services.mes.material_lot import SPLIT_CARRY_OVER, SPLIT_NOT_CARRIED
        fields = {f.name for f in MaterialLot._meta.concrete_fields}
        carried, not_carried = set(SPLIT_CARRY_OVER), set(SPLIT_NOT_CARRIED)
        self.assertEqual(fields - carried - not_carried, set(),
                         "new MaterialLot field(s): add each to SPLIT_CARRY_OVER or, with why, "
                         "to SPLIT_NOT_CARRIED")
        self.assertEqual((carried | not_carried) - fields, set(), "listed but not a field")
        self.assertEqual(carried & not_carried, set(), "in both lists")


class SplitCarriesWhatTheLotIsTests(_SupplyFixture):

    def test_a_piece_of_a_core_lot_is_cores(self):
        from Tracker.services.mes.material_lot import split_material_lot
        lot = self._lot("CORES", qty="10", holds_cores=True)
        child = split_material_lot(lot, Decimal(4))
        self.assertTrue(child.holds_cores)

    def test_a_piece_of_an_expired_lot_is_expired(self):
        from Tracker.services.life_tracking.shelf_life import (
            attach_shelf_life, is_lot_shelf_life_expired,
        )
        from Tracker.services.mes.material_lot import split_material_lot
        lot = self._lot("OLD-RESIN", qty="10", received_date=date.today() - timedelta(days=400),
                        expiration_date=date.today() - timedelta(days=5))
        attach_shelf_life(lot)
        self.assertTrue(is_lot_shelf_life_expired(lot), "fixture: the parent isn't expired")
        child = split_material_lot(lot, Decimal(4))
        self.assertTrue(is_lot_shelf_life_expired(child))


# --- rule 3: one lot choice ----------------------------------------------------------------

class B_CustomersOwnJobStagingTests(_StagingFixture):
    """B: a customer's own job — consumption drew their free-issue lot first, but the
    pick sheet neither counted it on hand nor named it."""

    def _acme_job(self, erp, units):
        from Tracker.models import Companies, Orders
        self.acme = getattr(self, "acme", None) or Companies.objects.create(
            tenant=self.tenant, name="Acme", description="")
        wo = self._job(erp, units=units)
        wo.related_order = Orders.objects.create(tenant=self.tenant, name=f"ORD-{erp}",
                                                 order_status="PENDING", company=self.acme)
        wo.save(update_fields=["related_order"])
        return wo

    def _lot(self, number, qty, owner=None):
        from Tracker.models import MaterialLot
        return MaterialLot.objects.create(
            tenant=self.tenant, material=self.seal, lot_number=number, quantity=Decimal(qty),
            quantity_remaining=Decimal(qty), unit_of_measure="EA", owner=owner,
            received_date=timezone.localdate(), received_by=self.user, status='ACCEPTED')

    def test_the_customers_lot_is_on_hand_and_picked_for_their_job(self):
        from Tracker.services.mes.staging import staging_list
        self._acme_job("WO-ACME", units=2)   # needs 4
        lot = self._lot("FREE", 10, owner=self.acme)
        m = staging_list(self.tenant)['stations'][0]['jobs'][0]['materials'][0]
        self.assertEqual((m['on_hand'], m['short'], [l['lot_id'] for l in m['lots']]),
                         (10.0, 0.0, [str(lot.id)]))

    def test_the_combined_pick_plans_each_customers_kit_for_their_job(self):
        """The walk sheet across both jobs: Acme's 4 from Acme's lot, ours 6 from ours —
        and our lot isn't offered twice."""
        from Tracker.services.mes.staging import consolidated_pick
        self._acme_job("WO-ACME2", units=2)   # 4
        self._job("WO-OURS", units=3)         # 6
        free = self._lot("FREE2", 4, owner=self.acme)
        ours = self._lot("OURS2", 6)
        row = next(r for r in consolidated_pick(self.tenant)['materials'] if r['material'] == "Seal Kit")
        self.assertEqual(row['short'], 0.0)
        self.assertEqual(sorted((l['lot_id'], l['take']) for l in row['lots']),
                         sorted([(str(free.id), 4.0), (str(ours.id), 6.0)]))


class _TwoLotDraw(_ConsumptionFixture):
    """Two lots of the seal kit; each unit draws 2."""

    def setUp(self):
        super().setUp()
        self.x = self._lot("X", qty=10)
        self.y = self._lot("Y", qty=10)

    def _other_job_picks(self, lot, qty):
        from Tracker.models import WorkOrder, WorkOrderStatus
        other = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-OTHER", quantity=1,
                                         process=self.process,
                                         workorder_status=WorkOrderStatus.IN_PROGRESS)
        self._pick(lot, qty, wo=other)

    def _drawn(self):
        from Tracker.models import MaterialUsage
        out = {}
        for u in MaterialUsage.objects.filter(part=self.parts[0]):
            out[u.lot.lot_number] = out.get(u.lot.lot_number, 0) + u.qty_consumed
        return out


class ToteCapTests(_TwoLotDraw):
    """A picked lot was drawn up to all that was left of it, not what this job's pick put
    in its tote — taking another job's tote stock."""

    slug = "inv-1208b-tote"

    def test_a_picked_lot_is_drawn_up_to_this_jobs_pick(self):
        from Tracker.services.mes.consumption import consume_for_step
        self._other_job_picks(self.x, 9)
        self._pick(self.x, 1)
        consume_for_step(self.parts[0], self.step, self.operator)
        self.assertEqual(self._drawn(), {"X": Decimal(1), "Y": Decimal(1)})


class PartialPickFallsBackToFefoTests(_TwoLotDraw):
    """A job whose pick covered part of a unit's draw drew only that, and reported the
    rest short, with stock on the shelf."""

    slug = "inv-1208b-partial"

    def test_the_rest_comes_from_stock(self):
        from Tracker.models import MaterialLot
        from Tracker.services.mes.consumption import consume_for_step
        MaterialLot.objects.filter(pk=self.x.pk).update(quantity=1, quantity_remaining=1)
        self.x.refresh_from_db()
        self._pick(self.x, 1)
        result = consume_for_step(self.parts[0], self.step, self.operator)
        self.assertEqual(self._drawn(), {"X": Decimal(1), "Y": Decimal(1)})
        self.assertEqual(result.shortfalls, [])


class Q_ConcurrentDrawsTests(_ConsumptionFixture):
    """Q: two units draw 2 each from one lot of 10, interleaved: draw A has the lot (10)
    in hand when draw B runs to completion. The lot was left at 8."""

    slug = "inv-1208b-race"

    def test_both_draws_come_off_the_lot(self):
        from Tracker.models import MaterialUsage
        from Tracker.services.mes.consumption import consume_for_step
        lot = self._lot("Q-1", qty=10)
        manager_cls = type(MaterialUsage.objects)
        orig_create = manager_cls.create
        state = {'nested': False}

        def create(mgr, *args, **kwargs):
            if mgr.model is MaterialUsage and not state['nested']:
                state['nested'] = True
                consume_for_step(self.parts[1], self.step, self.operator)   # B, in A's gap
            return orig_create(mgr, *args, **kwargs)

        with mock.patch.object(manager_cls, 'create', create):
            consume_for_step(self.parts[0], self.step, self.operator)       # A
        self.assertTrue(state['nested'], "fixture: the interleaving never happened")
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(6))


# --- splits and advancement --------------------------------------------------------------

class C_FreshReworkSplitVisitCapTests(TenantContextMixin, TestCase):
    """C: Rework capped at 1 visit; a multi-unit WO; the part reworked once and back on
    its lot; a second REWORK split gave it a second visit instead of escalating."""

    def setUp(self):
        super().setUp()
        from Tracker.models import (
            EdgeType, Parts, PartsStatus, PartTypes, Processes, ProcessStep, StepEdge,
            StepExecution, Steps, Substep, Tenant, WorkOrder, WorkOrderStatus,
        )
        self.tenant = Tenant.objects.create(name="C", slug="inv-1208b-cap", tier="PRO")
        self.set_tenant_context(self.tenant)
        self.user = get_user_model().objects.create_user(
            username="c-op", email="c@op.test", password="x", tenant=self.tenant)
        pt = PartTypes.objects.create(tenant=self.tenant, name="Widget")
        process = Processes.objects.create(tenant=self.tenant, name="P-C", part_type=pt)
        self.work = Steps.objects.create(tenant=self.tenant, part_type=pt, name="Work",
                                         step_type="TASK")
        self.rework = Steps.objects.create(tenant=self.tenant, part_type=pt, name="Rework",
                                           step_type="REWORK", max_visits=1)
        self.mrb = Steps.objects.create(tenant=self.tenant, part_type=pt, name="MRB Review",
                                        step_type="TASK")
        for i, s in enumerate((self.work, self.rework, self.mrb), start=1):
            ProcessStep.objects.create(process=process, step=s, order=i)
        StepEdge.objects.create(process=process, from_step=self.rework, to_step=self.mrb,
                                edge_type=EdgeType.ESCALATION)
        Substep.objects.create(tenant=self.tenant, step=self.rework, title="Re-inspect",
                               order=1, is_inspection_point=True)
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-C",
                                      workorder_status=WorkOrderStatus.IN_PROGRESS,
                                      quantity=2, process=process)
        self.parts = [Parts.objects.create(tenant=self.tenant, ERP_id=f"WO-C-{i}", part_type=pt,
                                           work_order=wo, step=self.work,
                                           part_status=PartsStatus.IN_PROGRESS)
                      for i in range(2)]
        StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.rework,
                                     visit_number=1, status="COMPLETED", exited_at=timezone.now())
        for p in self.parts:
            StepExecution.objects.create(tenant=self.tenant, part=p, step=self.work,
                                         visit_number=1, status="IN_PROGRESS")

    def test_a_second_rework_split_escalates(self):
        from Tracker.models import Parts, PartSplitReason, StepExecution
        from Tracker.services.mes.splits import split_part_from_lot
        result = split_part_from_lot(part=self.parts[0], reason=PartSplitReason.REWORK,
                                     user=self.user, rework_target_step=self.rework)
        part = Parts.objects.get(pk=self.parts[0].pk)
        self.assertEqual(part.step_id, self.mrb.id)
        self.assertEqual(result.moved_to_step_id, str(self.mrb.id))
        self.assertEqual(StepExecution.objects.filter(part=part, step=self.rework).count(), 1)

    def test_a_first_rework_split_still_goes_to_rework(self):
        from Tracker.models import Parts, PartSplitReason
        from Tracker.services.mes.splits import split_part_from_lot
        split_part_from_lot(part=self.parts[1], reason=PartSplitReason.REWORK, user=self.user,
                            rework_target_step=self.rework)
        self.assertEqual(Parts.objects.get(pk=self.parts[1].pk).step_id, self.rework.id)


class N_OriginStepAdvancesAfterReworkSplitTests(AdvancementEngineBase):
    """N: two units at step 0, one done, one failed and split to rework. Advancement was
    tried only at the rework step, so the done sibling — waiting only on it — stayed."""

    def test_the_sibling_moves_on(self):
        from Tracker.models import PartSplitReason, ProcessStep, Steps, Substep
        from Tracker.services.mes.splits import split_part_from_lot
        lot = _build_lot(tenant=self.tenant, user=self.user, part_type=self.part_type,
                         num_steps=2, num_parts=2, substeps_per_step=1, wo_erp_id="WO-N")
        step_a, step_b = lot['steps']
        rework = Steps.objects.create(tenant=self.tenant, part_type=self.part_type,
                                      name="Rework", step_type="REWORK")
        ProcessStep.objects.create(process=lot['process'], step=rework, order=5)
        Substep.objects.create(tenant=self.tenant, step=rework, title="Re-inspect", order=1,
                               is_inspection_point=True)
        failed, done = lot['parts']
        _complete_substeps_for_part(tenant=self.tenant, user=self.user, part=done,
                                    substeps=lot['substeps_by_step'][0])
        split_part_from_lot(part=failed, reason=PartSplitReason.REWORK, user=self.user,
                            rework_target_step=rework)
        failed.refresh_from_db()
        self.assertEqual(failed.step_id, rework.id)
        done.refresh_from_db()
        self.assertEqual(done.step_id, step_b.id)


# --- receipts and PO lines ----------------------------------------------------------------

class M_CorrectReceiptBackorderTests(_SupplyFixture):
    """M: 120 ordered, 100 keyed and the rest back-ordered; the receipt corrected to 120.
    The 20 still on order stayed, phantom supply."""

    def _receive(self, ordered, keyed):
        from Tracker.services.mes.material_lot import receive_expected_lot, record_expected_receipt
        a = record_expected_receipt(tenant=self.tenant, quantity=Decimal(ordered),
                                    promised_date=date.today() + timedelta(days=5),
                                    material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                    erp_po_number="PO-M", erp_po_line="1")
        receive_expected_lot(a, received_by=self.user, quantity=Decimal(keyed),
                             remainder="BACKORDERED")
        a.refresh_from_db()
        return a

    def _on_order(self):
        from django.db.models import Sum
        from Tracker.models import MaterialLot
        return MaterialLot.objects.filter(tenant=self.tenant, material=self.bar,
                                          status="ON_ORDER").aggregate(q=Sum("quantity"))["q"] or 0

    def test_corrected_to_the_whole_order_nothing_more_is_expected(self):
        from Tracker.services.mes.material_lot import correct_receipt
        a = self._receive(120, 100)
        correct_receipt(a, new_quantity=Decimal(120), reason="keyed 100, all 120 came",
                        user=self.user)
        a.refresh_from_db()
        self.assertEqual((self._on_order(), a.short_receipt), (0, ""))

    def test_corrected_down_more_is_expected(self):
        from Tracker.services.mes.material_lot import correct_receipt
        a = self._receive(120, 100)
        correct_receipt(a, new_quantity=Decimal(90), reason="keyed 100, 90 came", user=self.user)
        self.assertEqual(self._on_order(), 30)


class StillOwedIgnoresReturnedTests(_SupplyFixture):
    """A delivery sent back to the supplier counted as delivered: reopening the line's
    short delivery said nothing was owed, with the replacement still to come."""

    def test_a_returned_delivery_is_still_owed(self):
        from Tracker.models import MaterialLot
        from Tracker.services.mes.material_lot import (
            receive_expected_lot, record_expected_receipt, reopen_remainder,
        )
        due = date.today() + timedelta(days=5)
        a = record_expected_receipt(tenant=self.tenant, quantity=Decimal(100), promised_date=due,
                                    material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                    erp_po_number="PO-R", erp_po_line="1")
        receive_expected_lot(a, received_by=self.user, quantity=Decimal(60), remainder="CLOSED")
        c = record_expected_receipt(tenant=self.tenant, quantity=Decimal(40), promised_date=due,
                                    material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                    erp_po_number="PO-R", erp_po_line="1")
        receive_expected_lot(c, received_by=self.user, quantity=Decimal(40))
        MaterialLot.objects.filter(pk=c.pk).update(status="RETURNED")
        a.refresh_from_db()
        expected = reopen_remainder(a, user=self.user, reason="the 40 went back")
        self.assertEqual(expected.quantity, Decimal(40))


# --- the plant's date ---------------------------------------------------------------------

EVENING = datetime(2026, 3, 11, 0, 30, tzinfo=dt_tz.utc)   # 20:30 on 10 Mar in New York


class P_ScheduleStartIsPlantDateTests(_ConsumptionFixture):
    """P: a step at 20:30 local in a New York plant read as the next day (UTC's), so its
    material was needed a day late."""

    slug = "inv-1208b-plantdate"

    def test_the_start_date_is_the_plant_date(self):
        from Tracker.models import Equipments, ScheduledTask, ScheduleResult
        from Tracker.services.mes.requirements import _active_schedule_starts
        self.tenant.default_timezone = "America/New_York"
        self.tenant.save(update_fields=["default_timezone"])
        sched = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=EVENING,
                                              horizon_end=EVENING + timedelta(days=30),
                                              is_active=True)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=sched, part=self.parts[0],
                                     step=self.step, machine=Equipments.objects.create(
                                         tenant=self.tenant, name="M-P"),
                                     start_time=EVENING, end_time=EVENING + timedelta(hours=1))
        self.assertEqual(_active_schedule_starts(self.tenant)[(self.wo.id, self.step.id)],
                         date(2026, 3, 10))


class EveningFinishOnTheDueDateTests(TenantContextMixin, TestCase):
    """P's siblings: a task finishing at 21:30 in New York on its due date read as late —
    tagged with a late cause, and `is_late` on the board."""

    def setUp(self):
        super().setUp()
        from Tracker.models import (
            Parts, PartTypes, Processes, ScheduledTask, ScheduleResult, Steps, Tenant, WorkOrder,
            WorkOrderStatus,
        )
        self.tenant = Tenant.objects.create(name="EV", slug="inv-1208b-late", tier="PRO",
                                            default_timezone="America/New_York")
        self.set_tenant_context(self.tenant)
        pt = PartTypes.objects.create(tenant=self.tenant, name="PT")
        proc = Processes.objects.create(tenant=self.tenant, name="P", part_type=pt)
        step = Steps.objects.create(tenant=self.tenant, part_type=pt, name="Op")
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-EV", quantity=1,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS, process=proc,
                                      expected_completion=date(2026, 3, 10))
        part = Parts.objects.create(tenant=self.tenant, ERP_id="EV-1", part_type=pt,
                                    work_order=wo, step=step)
        self.sched = ScheduleResult.objects.create(
            tenant=self.tenant, horizon_start=EVENING - timedelta(days=1),
            horizon_end=EVENING + timedelta(days=5), is_active=True)
        end = datetime(2026, 3, 11, 1, 30, tzinfo=dt_tz.utc)   # 21:30 on 10 Mar in New York
        self.task = ScheduledTask.objects.create(
            tenant=self.tenant, schedule=self.sched, part=part, step=step,
            start_time=end - timedelta(hours=1), end_time=end, material_shortage=True)

    def test_no_late_cause(self):
        from Tracker.models import ScheduledTask
        from Tracker.services.scheduling.late_cause import attribute_late_causes
        attribute_late_causes(self.sched)
        self.assertEqual(ScheduledTask.objects.get(pk=self.task.pk).late_cause, "")

    def test_not_late_on_the_board(self):
        from Tracker.serializers.scheduling import ScheduledTaskSerializer
        self.assertFalse(ScheduledTaskSerializer(self.task).data["is_late"])
