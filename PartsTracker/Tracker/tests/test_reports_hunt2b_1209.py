"""Reports hunt round 2b, 2026-12-09 (batch 26): documents re-deriving rules a service
owns. Each test failed on the code before its fix (the should-stay cases say so)."""
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase

from Tracker.models import (
    BOM, BOMLine, Material, Parts, PartTypes, Processes, ProcessStep, Steps, WorkOrder,
    WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase


# --- B1 / B2: the BOM report --------------------------------------------------------------

class BomReportTests(TenantTestCase):

    def _ctx(self, bom):
        from Tracker.reports.adapters.bom_report import BOMReportAdapter
        return BOMReportAdapter().build_context({"id": bom.id}, self.user_a, self.tenant_a)

    def test_ten_reads_ten_and_a_deleted_line_is_off_it(self):
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Injector")
        comp = PartTypes.objects.create(tenant=self.tenant_a, name="Nozzle")
        bom = BOM.objects.create(tenant=self.tenant_a, part_type=pt, revision="A",
                                 bom_type="ASSEMBLY", status="RELEASED", is_current_version=True)
        BOMLine.objects.create(tenant=self.tenant_a, bom=bom, component_type=comp,
                               quantity=Decimal(10), source="MAKE", line_number=1)
        BOMLine.objects.create(tenant=self.tenant_a, bom=bom, component_type=comp,
                               quantity=Decimal(1), source="MAKE", line_number=2, archived=True)
        lines = self._ctx(bom).lines
        self.assertEqual([l.quantity for l in lines], ["10"])           # B1 "1E+1"; B2 two rows


# --- B3: the dispatch list ------------------------------------------------------------------

class DispatchListLiveTests(TenantTestCase):

    def test_deleted_units_and_jobs_arent_dispatched(self):
        from Tracker.reports.adapters.dispatch_list import DispatchListAdapter
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Shaft")
        proc = Processes.objects.create(tenant=self.tenant_a, name="P", part_type=pt)
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Turn")
        ProcessStep.objects.create(process=proc, step=step, order=1)
        live = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-LIVE", quantity=1,
                                        process=proc, workorder_status=WorkOrderStatus.IN_PROGRESS)
        gone = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-GONE", quantity=1,
                                        process=proc, workorder_status=WorkOrderStatus.IN_PROGRESS,
                                        archived=True)
        Parts.objects.create(tenant=self.tenant_a, ERP_id="U-1", part_type=pt, work_order=live,
                             step=step, part_status="IN_PROGRESS")
        Parts.objects.create(tenant=self.tenant_a, ERP_id="U-GONE", part_type=pt, work_order=live,
                             step=step, part_status="IN_PROGRESS", archived=True)
        Parts.objects.create(tenant=self.tenant_a, ERP_id="U-2", part_type=pt, work_order=gone,
                             step=step, part_status="IN_PROGRESS")
        ctx = DispatchListAdapter().build_context({}, self.user_a, self.tenant_a)
        wos = [i for g in ctx.groups for i in g.items]
        self.assertEqual([w.wo_number for w in wos], ["WO-LIVE"])


# --- B5 / B9 / U1: one stock rule, one plan per item, each lot its own place ------------------

class ConsumptionRulesTests(SimpleTestCase):

    def test_a_reman_recoverable_line_isnt_drawn_from_stock(self):             # B5
        from Tracker.services.mes.consumption import draws_from_stock
        line = mock.Mock()
        with mock.patch("Tracker.services.mes.bom.line_allows_recovery", return_value=True):
            self.assertFalse(draws_from_stock(line, is_reman=True))
            self.assertTrue(draws_from_stock(line, is_reman=False))         # should stay

    def test_two_lines_of_one_item_share_its_lots(self):                       # B9
        from Tracker.services.mes import consumption
        lot = {"lot_id": "1", "lot_number": "LOT-A", "storage_location": "Shelf 1",
               "expiration_date": None, "take": 5.0, "owner_id": None}
        with mock.patch.object(consumption, "plan_draw", return_value=[lot]) as planned:
            plans = consumption.plan_lines([("K", Decimal(3)), ("K", Decimal(3))], tenant=None)
        planned.assert_called_once()                         # one plan for the item's total
        self.assertEqual([[p["take"] for p in plan] for plan in plans], [[3.0], [2.0]])

    def test_each_lot_names_its_own_place(self):                               # U1
        from Tracker.services.mes.consumption import pick_text
        plan = [{"lot_number": "LOT-A", "storage_location": "Shelf 1", "take": 3.0},
                {"lot_number": "LOT-B", "storage_location": "Overflow 4", "take": 2.0}]
        self.assertEqual(pick_text(plan), "LOT-A · Shelf 1 (3), LOT-B · Overflow 4 (2)")


# --- B5 / B7: the shelf sweep -----------------------------------------------------------------

def _staging(materials):
    import uuid
    return {"stations": [{"name": "Bench", "short_count": 0, "jobs": [
        {"work_order_id": str(uuid.uuid4()), "step_id": str(uuid.uuid4()), "erp_id": "WO-1",
         "step_name": "Assemble", "staged_at": None, "materials": materials}]}],
        "window_hours": 8, "from": None, "to": None, "is_stale": False, "note": ""}


class ConsolidatedPickTests(TenantTestCase):

    def _pick(self, materials):
        from Tracker.services.mes import staging
        with mock.patch.object(staging, "staging_list", return_value=_staging(materials)), \
                mock.patch("Tracker.services.mes.consumption.plan_draw", return_value=[]):
            return staging.consolidated_pick(self.tenant_a)["materials"]

    def _m(self, needed, **kw):
        return {"kind": "MATERIAL", "material_id": "m1", "material": "Seal", "needed": needed,
                "on_hand": 0.0, "short": 0.0, "optional": False, **kw}

    def test_a_teardown_line_isnt_pulled(self):                                # B5
        self.assertEqual(self._pick([self._m(2.0, from_teardown=True)]), [])

    def test_sums_dont_carry_float_noise(self):                                # B7
        from Tracker.reports.adapters.base import quantity_text
        [row] = self._pick([self._m(0.1), self._m(0.2)])
        self.assertEqual(quantity_text(row["needed"]), "0.3")


# --- B4 / U2: the kit sheet reads as the screen ----------------------------------------------

class KitSheetTests(TenantTestCase):

    def test_teardown_and_optional_lines_read_as_the_screen(self):
        from Tracker.reports.adapters.staging_list import StagingListAdapter
        mats = [
            {"material": "Nozzle", "needed": 1.0, "short": 0.0, "from_teardown": True, "lots": [],
             "pick": ""},
            {"material": "Shim", "needed": 4.0, "short": 0.0, "optional": True, "expected": 1.0,
             "lots": [], "pick": ""},
        ]
        data = _staging(mats)
        data["stations"][0]["jobs"][0].update(part_type="", units=1, starts_at=None,
                                              machine="", fixtures=[])
        with mock.patch("Tracker.services.mes.staging.staging_list", return_value=data):
            ctx = StagingListAdapter().build_context({}, self.user_a, self.tenant_a)
        nozzle, shim = ctx.stations[0].jobs[0].materials
        self.assertTrue(nozzle.from_teardown)
        self.assertEqual((shim.optional, shim.expected, shim.is_short), (True, "1", False))


# --- B6: cycle-count difference -----------------------------------------------------------------

class CountDifferenceTests(SimpleTestCase):

    def test_the_difference_is_exact(self):
        from Tracker.services.mes.cycle_count import _difference
        # 1.1 − 4.3 in floats is −3.1999999999999997.
        line = {"counted": 1.1, "expected": 4.3, "location_id": "L1"}
        self.assertEqual(_difference(line), ("SHORT", 4.3, -3.2))


# --- B10: labels for a job's live units ------------------------------------------------------

class LabelBatchLiveTests(TenantTestCase):

    def test_a_deleted_unit_gets_no_label(self):
        from Tracker.reports.adapters.part_id_label_batch import PartIdLabelBatchParamsSerializer
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-L", quantity=2,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS)
        keep = Parts.objects.create(tenant=self.tenant_a, ERP_id="L-1", part_type=pt, work_order=wo)
        Parts.objects.create(tenant=self.tenant_a, ERP_id="L-GONE", part_type=pt, work_order=wo,
                             archived=True)
        s = PartIdLabelBatchParamsSerializer(data={"work_order_id": str(wo.id)},
                                             context={"user": self.user_a})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertEqual(s.validated_data["_resolved_part_ids"], [keep.id])


# ====================================================================================
# Re-hunt additions (E1–E4) and the plausibles
# ====================================================================================

from datetime import datetime, timedelta  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from Tracker.tests.test_supply_hunt1_1110 import _ConsumptionFixture  # noqa: E402


class UsableStockTests(_ConsumptionFixture):
    """E1(a): an expired lot is on the shelf, not usable stock."""
    slug = "hunt2b-usable"

    def test_an_expired_lot_isnt_available(self):
        from Tracker.services.core.clock import tenant_today
        from Tracker.services.mes.consumption import available_quantity
        self._lot("L-GOOD", qty=3)
        expired = self._lot("L-OLD", qty=10)
        type(expired).objects.filter(pk=expired.pk).update(
            expiration_date=tenant_today(self.tenant) - timedelta(days=1))
        self.assertEqual(available_quantity(self.seal.id, self.tenant), Decimal(3))


class HoldExpiredStockTests(_ConsumptionFixture):
    """E1(b): the hourly sweep holds an accepted lot whose shelf life ran out — on ITS
    plant's day: at 22:00 New York on the eve of its expiry it isn't expired yet."""
    slug = "hunt2b-hold"

    def test_a_lot_is_held_from_its_plant_expiry_day(self):
        from Tracker.services.life_tracking.shelf_life import attach_shelf_life
        from Tracker.tasks import hold_expired_stock
        self.tenant.default_timezone = "America/New_York"
        self.tenant.save(update_fields=["default_timezone"])
        day = datetime(2026, 12, 10).date()
        lot = self._lot("L-EXP", qty=5)
        type(lot).objects.filter(pk=lot.pk).update(received_date=day - timedelta(days=30),
                                                   expiration_date=day)
        lot.refresh_from_db()
        attach_shelf_life(lot)
        eve = datetime(2026, 12, 9, 22, 0, tzinfo=ZoneInfo("America/New_York"))   # 03:00 UTC 12/10
        with mock.patch("django.utils.timezone.now", return_value=eve):
            hold_expired_stock()
        lot.refresh_from_db()
        self.assertEqual(lot.status, "ACCEPTED")
        after = datetime(2026, 12, 10, 0, 30, tzinfo=ZoneInfo("America/New_York"))
        with mock.patch("django.utils.timezone.now", return_value=after):
            hold_expired_stock()
            hold_expired_stock()   # idempotent
        lot.refresh_from_db()
        from Tracker.services.qms.lot_holds import holds
        self.assertEqual((lot.status, holds(lot)), ("QUARANTINE", ["SHELF_LIFE_EXPIRED"]))


class OwedLinesClaimFirstTests(SimpleTestCase):                              # E2

    def test_an_optional_line_listed_first_doesnt_take_a_required_lines_stock(self):
        from Tracker.services.mes import consumption
        lot = {"lot_id": "1", "lot_number": "LOT-A", "storage_location": "", "expiration_date": None,
               "take": 5.0, "owner_id": None}
        with mock.patch.object(consumption, "plan_draw", return_value=[lot]):
            optional, required = consumption.plan_lines(
                [("K", Decimal(3), True), ("K", Decimal(3), False)], tenant=None)
        self.assertEqual(([p["take"] for p in optional], [p["take"] for p in required]),
                         ([2.0], [3.0]))


class SweepCarriesOptionalTests(ConsolidatedPickTests):                       # E3

    def test_an_optional_row_reads_up_to_and_expected(self):
        [row] = self._pick([self._m(4.0, optional=True, expected=1.0)])
        self.assertEqual((row["optional"], row["expected"]), (True, 1.0))
        self.assertTrue(row["drops"][0]["optional"])


class PickReservationReleaseTests(_ConsumptionFixture):                      # E4
    slug = "hunt2b-release"

    def test_a_cancelled_jobs_pick_holds_nothing(self):
        from Tracker.services.mes.consumption import reserved_by_lot, reserved_quantity
        from Tracker.services.mes.work_order import cancel_work_order
        lot = self._lot("L-PICK", qty=10)
        self._pick(lot, 4)
        self.assertEqual(reserved_quantity(self.seal.id, self.tenant), Decimal(4))
        cancel_work_order(self.wo, user=self.operator)
        self.assertEqual(reserved_quantity(self.seal.id, self.tenant), Decimal(0))
        self.assertEqual(reserved_by_lot(self.key, self.tenant), {})

    def test_a_closed_jobs_pick_isnt_read_as_held(self):
        from Tracker.models import WorkOrder
        from Tracker.services.mes.consumption import reserved_quantity
        self._pick(self._lot("L-PICK2", qty=10), 4)
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status="COMPLETED")
        self.assertEqual(reserved_quantity(self.seal.id, self.tenant), Decimal(0))


class StagedMarkTests(_ConsumptionFixture):                                  # plausible
    """A kit drawn since it was marked staged doesn't mark the job's next batch."""
    slug = "hunt2b-staged"

    def test_a_drawn_kits_mark_no_longer_counts(self):
        from django.utils import timezone as tz
        from Tracker.models import MaterialStagingLine
        from Tracker.services.mes.staging import _staged_map
        line = self._pick(self._lot("L-ST", qty=10), 4)
        key = (str(self.wo.id), str(self.step.id))
        self.assertIsNotNone(_staged_map(self.tenant, [key])[key]["staged_at"])
        MaterialStagingLine.objects.filter(pk=line.pk).update(
            issued_at=tz.now() + timedelta(seconds=5))
        self.assertIsNone(_staged_map(self.tenant, [key])[key]["staged_at"])


class RemanOptionalNotDrawnTests(SimpleTestCase):                            # plausible

    def test_a_reman_optional_line_isnt_drawn_from_stock(self):
        from Tracker.services.mes.consumption import draws_from_stock
        line = mock.Mock(is_optional=True)
        with mock.patch("Tracker.services.mes.bom.line_allows_recovery", return_value=False):
            self.assertFalse(draws_from_stock(line, is_reman=True))


class RequisitionTerminalStepTests(_ConsumptionFixture):                     # plausible
    """A line consumed at the terminal step the route reaches (packing at Ship) is on
    the route, not "not on this job's route"."""
    slug = "hunt2b-terminal"

    def test_a_line_consumed_at_ship_is_on_the_route(self):
        from Tracker.models import BOMLine, Material, ProcessStep, StepEdge, Steps
        from Tracker.reports.adapters.pick_list import PickListAdapter
        ship = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Ship",
                                    step_type="TASK", is_terminal=True, terminal_status="SHIPPED")
        ProcessStep.objects.create(process=self.process, step=ship, order=2)
        StepEdge.objects.create(process=self.process, from_step=self.step, to_step=ship,
                                edge_type="DEFAULT")
        box = Material.objects.create(tenant=self.tenant, name="Shipping box")
        bom = BOMLine.objects.filter(material=self.seal).first().bom
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=box, quantity=1,
                               source="BUY", consumed_at_step=ship)
        ctx = PickListAdapter().build_context({"id": self.wo.id}, user=None, tenant=self.tenant)
        row = next(i for i in ctx.items if i.component_name == "Shipping box")
        self.assertNotEqual(row.not_picked_reason, "not on this job's route")
