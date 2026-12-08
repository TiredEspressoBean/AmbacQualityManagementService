"""Inventory / material-lot hunt 2026-12-08 (batch 9): each test reproduces one finding
and failed on the code before its fix. Numbers are the batch's."""
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from Tracker.tests.base import TenantContextMixin
from Tracker.tests.test_optional_usage import _Fixture as _OptionalFixture
from Tracker.tests.test_supply_hunt1_1110 import _ConsumptionFixture, _SupplyFixture


class _StagingFixture(TenantContextMixin, TestCase):
    """test_staging_list's shop — a station, a scheduled step, a 2-per-unit seal kit — as
    a fixture (subclassing that TestCase would run its tests again)."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model
        from Tracker.models import (
            BOM, BOMLine, Equipments, Material, PartTypes, Processes, ProcessStep, ScheduleResult,
            Steps, Tenant, WorkCenter,
        )
        self.tenant = Tenant.objects.create(name="ST9", slug="inv-1208-staging", tier="PRO")
        self.set_tenant_context(self.tenant)
        self.user = get_user_model().objects.create_user(
            username="st9-op", email="st9@c.test", password="x", tenant=self.tenant)
        wc = WorkCenter.objects.create(tenant=self.tenant, name="Teardown Bay", code="TD")
        self.machine = Equipments.objects.create(tenant=self.tenant, name="DP-1", is_schedulable=True)
        wc.equipment.add(self.machine)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Injector")
        self.process = Processes.objects.create(tenant=self.tenant, name="P", part_type=self.pt)
        self.step = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Teardown",
                                         step_type="TASK", work_center=wc)
        ProcessStep.objects.create(process=self.process, step=self.step, order=1)
        self.seal = Material.objects.create(tenant=self.tenant, name="Seal Kit")
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, bom_type='ASSEMBLY',
                                 status='RELEASED', version=1)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=self.seal, quantity=2,
                               source='BUY', consumed_at_step=self.step)
        self.now = timezone.now()
        self.schedule = ScheduleResult.objects.create(
            tenant=self.tenant, horizon_start=self.now, horizon_end=self.now + timedelta(days=30),
            is_active=True)

    def _job(self, erp, units):
        from Tracker.models import Parts, ScheduledTask, WorkOrder, WorkOrderStatus
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id=erp, quantity=units,
                                      process=self.process, workorder_status=WorkOrderStatus.IN_PROGRESS)
        start = self.now + timedelta(hours=1)
        for i in range(units):
            p = Parts.objects.create(tenant=self.tenant, ERP_id=f"{erp}-P{i}", part_type=self.pt,
                                     work_order=wo, step=self.step)
            ScheduledTask.objects.create(tenant=self.tenant, schedule=self.schedule, part=p,
                                         step=self.step, machine=self.machine, start_time=start,
                                         end_time=start + timedelta(hours=1))
        return wo

    def _stock(self, qty):
        from Tracker.models import MaterialLot
        return MaterialLot.objects.create(
            tenant=self.tenant, material=self.seal, lot_number="L1", quantity=Decimal(str(qty)),
            quantity_remaining=Decimal(str(qty)), unit_of_measure="EA",
            received_date=timezone.localdate(), received_by=self.user, status='ACCEPTED')


# --- lots & stock -----------------------------------------------------------------------

class LotNumberAfterASplitTests(_SupplyFixture):
    """#1: a split piece ('…-00042-01') was the highest lot number, didn't parse, and the
    next receipt was numbered 00001 — a duplicate, refused as 'already in use'."""

    def test_the_next_number_follows_the_highest_whole_lot(self):
        from Tracker.services.core.clock import tenant_today
        from Tracker.services.mes.material_lot import next_lot_number
        year = tenant_today(self.tenant).year
        self._lot(f"LOT-{year}-00042")
        self._lot(f"LOT-{year}-00042-01")
        self.assertEqual(next_lot_number(self.tenant), f"LOT-{year}-00043")


class SplitPieceKeepsItsOwnHoldTests(_SupplyFixture):
    """#2: a piece split off ACCEPTED stock and held on its own was taken for a
    'following' piece once its parent was held — its hold overwritten, with no record."""

    def test_a_held_piece_of_accepted_stock_keeps_its_own_hold(self):
        from Tracker.services.mes.material_lot import split_material_lot
        from Tracker.services.qms import lot_holds
        parent = self._lot("H2-P", qty="100")
        child = split_material_lot(parent, Decimal(10))
        lot_holds.hold(child, "MANUAL")
        parent.refresh_from_db()
        lot_holds.hold(parent, "SUPPLIER_SUSPENDED")
        child.refresh_from_db()
        self.assertEqual(lot_holds.holds(child), ["MANUAL"])


class SplitPartReworkMovesItTests(_ConsumptionFixture):
    """#3: a part already split off its lot, sent to rework with a target step, was
    reported 'already split' and never moved — stranded."""

    slug = "inv-1208-rework"

    def test_an_already_split_part_goes_to_the_rework_step(self):
        from Tracker.models import Parts, PartSplitReason, ProcessStep, Steps, Substep
        from Tracker.services.mes.splits import split_part_from_lot
        rework = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Rework",
                                      step_type="TASK")
        ProcessStep.objects.create(process=self.process, step=rework, order=2)
        Substep.objects.create(tenant=self.tenant, step=rework, title="Re-inspect", order=1,
                               is_inspection_point=True)
        part = self.parts[0]
        Parts.objects.filter(pk=part.pk).update(split_from_lot=True,
                                                lot_split_reason=PartSplitReason.QUARANTINE)
        part.refresh_from_db()
        result = split_part_from_lot(part=part, reason=PartSplitReason.REWORK, user=self.operator,
                                     rework_target_step=rework)
        part.refresh_from_db()
        self.assertEqual(part.step_id, rework.id)
        self.assertEqual(result.moved_to_step_id, str(rework.id))


class ReopenOwesOnlyWhatTheLineStillOwesTests(_SupplyFixture):
    """#4: reopening a delivery closed short re-ordered its whole gap, ignoring a later
    delivery on the same PO line that had already brought it."""

    def test_nothing_is_reordered_once_the_line_is_complete(self):
        from Tracker.services.mes.material_lot import (
            receive_expected_lot, record_expected_receipt, reopen_remainder,
        )
        due = date.today() + timedelta(days=5)
        a = record_expected_receipt(tenant=self.tenant, quantity=Decimal(100), promised_date=due,
                                    material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                    erp_po_number="PO-77", erp_po_line="1")
        receive_expected_lot(a, received_by=self.user, quantity=Decimal(60), remainder="CLOSED")
        c = record_expected_receipt(tenant=self.tenant, quantity=Decimal(40), promised_date=due,
                                    material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                    erp_po_number="PO-77", erp_po_line="1")
        receive_expected_lot(c, received_by=self.user, quantity=Decimal(40))
        a.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "nothing left owed"):
            reopen_remainder(a, user=self.user, reason="closed by mistake")


# --- consumption / BOM ------------------------------------------------------------------

class CustomerStockCoversOnlyTheirJobTests(_ConsumptionFixture):
    """#5: a customer's free-issue lot counted as on hand for any job."""

    slug = "inv-1208-owner"

    def test_another_customers_lot_is_not_this_jobs_stock(self):
        from Tracker.models import Companies
        from Tracker.services.mes.requirements import work_order_material_requirements
        lot = self._lot("FREE-ISSUE", qty=10)
        lot.owner = Companies.objects.create(tenant=self.tenant, name="Acme", description="")
        lot.save(update_fields=["owner"])
        row = next(r for r in work_order_material_requirements(self.wo)["rows"]
                   if r["component"] == "Seal Kit")
        self.assertEqual(row["on_hand"], 0.0)


class OptionalAnswerSurvivesABomRevisionTests(_OptionalFixture):
    """#6: the 'used?' answer is keyed by BOM line id; a released revision copies its
    lines with new ids, so the answer for the old line was never applied."""

    def test_the_answer_is_drawn_after_a_revision(self):
        from Tracker.models import BOM, BOMLine
        from Tracker.services.mes.consumption import consume_for_step
        self._stock()
        BOMLine.objects.filter(pk=self.line.pk).update(line_number=1)
        substep = self._ask()
        self._answer(self.parts[0], substep, used=True, quantity="1")
        # A revision released: its line is a copy with a new id.
        v2 = BOM.objects.create(tenant=self.tenant, part_type=self.pt, bom_type='ASSEMBLY',
                                revision="B", status='RELEASED', version=2)
        BOMLine.objects.create(tenant=self.tenant, bom=v2, material=self.seal, quantity=1,
                               source='BUY', consumed_at_step=self.step, is_optional=True,
                               usage_percent=Decimal("25"), line_number=1)
        consume_for_step(self.parts[0], self.step, self.operator)
        self.assertEqual(self._drawn(), Decimal(1), "the unit said it used one")


# --- counts & locations -----------------------------------------------------------------

class _CountFixture(_SupplyFixture):
    def _count(self, where, entries, reasons=None, apply=True):
        from Tracker.services.mes import cycle_count as cc
        c = cc.start_count(self.tenant, self.user, location=where)
        cc.record_count(c, entries)
        cc.submit_count(c, self.user)
        if apply:
            diffs = cc.variances(c)
            cc.apply_count(c, self.user, note="real",
                           reasons=reasons or {f"{v['kind']}:{v['id']}": "NOT_BOOKED" for v in diffs})
        c.refresh_from_db()
        return c


class CountSkipsALotThatMovedTests(_CountFixture):
    """#7: a lot moved while its count was open was zeroed where it now is."""

    def test_a_lot_counted_missing_here_but_moved_since_is_left_alone(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import move_lot
        lot = self._lot("M7", qty="100", where="Rack A7")
        from Tracker.services.mes.locations import seed_location
        seed_location(self.tenant, "Rack B7")
        c = cc.start_count(self.tenant, self.user, location="Rack A7")
        cc.record_count(c, [{"kind": "LOT", "id": str(lot.id), "counted": 0}])
        move_lot(lot, to="Rack B7", user=self.user, reason="needed on line 2")
        cc.submit_count(c, self.user)
        cc.apply_count(c, self.user, note="real", reasons={f"LOT:{lot.id}": "NOT_BOOKED"})
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(100))


class FoundLotAppliesTheDifferenceTests(_CountFixture):
    """#8: a lot found here was set to the count taken at scan time, undoing what was
    drawn from it before the count was applied."""

    def test_a_draw_after_the_scan_is_kept(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.material_lot import adjust_quantity
        lot = self._lot("F8", qty="50", where="Rack Elsewhere")
        self._lot("F8-HOME", qty="5", where="Rack A8")
        c = cc.start_count(self.tenant, self.user, location="Rack A8")
        cc.record_count(c, [{"kind": "LOT", "id": str(lot.id), "counted": 50}])
        adjust_quantity(lot, new_quantity=Decimal(40), reason="drawn for a job", user=self.user)
        cc.submit_count(c, self.user)
        cc.apply_count(c, self.user, note="real", reasons={f"LOT:{lot.id}": "MISPLACED"})
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(40))


class FoundLotMustBeCountableTests(_CountFixture):
    """#9: a found lot was taken in any status; applying then failed on a rejected one
    and blocked the whole count."""

    def test_a_rejected_lot_is_refused_when_scanned(self):
        from Tracker.services.mes import cycle_count as cc
        rejected = self._lot("R9", qty="20", status="REJECTED", where="MRB")
        self._lot("R9-HOME", qty="5", where="Rack A9")
        c = cc.start_count(self.tenant, self.user, location="Rack A9")
        with self.assertRaises(ValueError):
            cc.record_count(c, [{"kind": "LOT", "id": str(rejected.id), "counted": 20}])


class CadenceCountsOnlyCountableStockTests(_SupplyFixture):
    """#10: a location holding only held/rejected lots counted as holding the item, so it
    stayed due for a count that can never take it."""

    def test_a_location_with_only_held_stock_isnt_held_stock(self):
        from Tracker.services.mes.count_cadence import _held
        self._lot("Q10", qty="20", status="QUARANTINE", where="MRB cage")
        self.assertNotIn(("MATERIAL", self.bar.id), _held(self.tenant))


class StagingOnHandIsOurStockTests(_StagingFixture):
    """#11: the staging list's on hand counted customer-owned lots."""

    def test_a_customers_lot_isnt_on_hand_for_the_list(self):
        from Tracker.models import Companies
        from Tracker.services.mes.staging import staging_list
        self._job("WO-OWN", units=2)
        lot = self._stock(100)
        lot.owner = Companies.objects.create(tenant=self.tenant, name="Acme", description="")
        lot.save(update_fields=["owner"])
        m = staging_list(self.tenant)['stations'][0]['jobs'][0]['materials'][0]
        self.assertEqual(m['on_hand'], 0.0)


class ConsolidatedPickExcludesItsOwnPicksTests(_StagingFixture):
    """#12: the shelf sweep held the sheet's own picks against itself — a reprint showed
    shortages for stock already in its totes."""

    def test_a_reprinted_sheet_isnt_short_for_its_own_picks(self):
        from Tracker.services.mes.staging import consolidated_pick, record_pick
        a = self._job("WO-PA", units=2)
        b = self._job("WO-PB", units=3)
        lot = self._stock(10)
        for wo, qty in ((a, 4), (b, 6)):
            record_pick(self.tenant, wo.id, self.step.id, self.seal.id, qty,
                        [{'lot_id': str(lot.id), 'lot_number': lot.lot_number, 'qty': qty}],
                        self.user, qty_required=qty)
        row = next(r for r in consolidated_pick(self.tenant)['materials'] if r['material'] == "Seal Kit")
        self.assertEqual(row['short'], 0.0)


class ReimportBlankExpiryTests(_SupplyFixture):
    """#13: a blank expiration on a re-upload read as 'changed', and was refused."""

    def test_a_blank_expiry_is_not_given_not_cleared(self):
        from Tracker.services.mes.stock_import import import_stock_rows
        row = {"lot_number": "OB-13", "item": "Bar stock 4140", "quantity": "25", "unit": "ft",
               "expiration_date": "2028-06-30"}
        self.assertEqual(import_stock_rows(tenant=self.tenant, rows=[dict(row)])["created"], 1)
        again = import_stock_rows(tenant=self.tenant, rows=[{**row, "expiration_date": ""}])
        self.assertEqual((again["unchanged"], again["errors"]), (1, 0), again)


class MissingUnitFoundBeforeApplyTests(_CountFixture):
    """#14: a unit another count found and moved before this one was applied stayed on
    the missing list."""

    def test_found_elsewhere_before_this_count_applied_is_not_missing(self):
        from Tracker.models import Parts, PartTypes
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import seed_location
        pt = PartTypes.objects.create(tenant=self.tenant, name="Nozzle")
        unit = Parts.objects.create(tenant=self.tenant, ERP_id="NZ-14", part_type=pt,
                                    location=seed_location(self.tenant, "Rack M14"))
        seed_location(self.tenant, "Rack N14")
        first = cc.start_count(self.tenant, self.user, location="Rack M14")
        cc.record_count(first, [{"kind": "PART", "id": str(unit.id), "counted": 0}])
        cc.submit_count(first, self.user)
        # Found on another rack, by a count applied first.
        self._lot("N14-STOCK", qty="1", where="Rack N14")
        self._count("Rack N14", [{"kind": "PART", "id": str(unit.id), "counted": 1}])
        cc.apply_count(first, self.user, note="real", reasons={f"PART:{unit.id}": "UNKNOWN"})
        self.assertEqual([m["serial"] for m in cc.missing_units(self.tenant)], [])


# --- user rulings ---------------------------------------------------------------------

class DuplicateLotInSheetTests(_SupplyFixture):
    """#15 (ruling): one lot number twice in a sheet is refused, naming the rows."""

    def test_both_rows_are_refused(self):
        from Tracker.services.mes.stock_import import import_stock_rows
        row = {"lot_number": "OB-15", "item": "Bar stock 4140", "quantity": "25", "unit": "ft"}
        out = import_stock_rows(tenant=self.tenant, rows=[dict(row), {**row, "quantity": "30"}])
        self.assertEqual((out["created"], out["errors"]), (0, 2), out)
        self.assertIn("rows 1 and 2", out["rows"][0]["detail"])


class ShortageRoundsUpTests(_ConsumptionFixture):
    """#16 (ruling): a shortage of 2.4 is 3 to buy, not 2."""

    slug = "inv-1208-ceil"

    def test_qty_short_rounds_up(self):
        from Tracker.models import BOMLine
        from Tracker.services.mes.requirements import sourcing_requirements
        BOMLine.objects.filter(material=self.seal).update(quantity=Decimal("1.2"))   # 2 units → 2.4
        row = next(r for r in sourcing_requirements(self.tenant)['source']
                   if r['material'] == "Seal Kit")
        self.assertEqual(row['qty_short'], 3)
