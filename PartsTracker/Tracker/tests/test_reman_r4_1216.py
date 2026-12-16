"""Reman round 4 — 2026-12-16 (batch 46). Each test failed on the code before its change
(batch 45's, 4e8f293c), except the migration's own check.

User ruling (12/16): a life reset starts a fresh life — the old life's extension goes.
"""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TransactionTestCase

from Tracker.services.reman.core_part import create_core
from Tracker.tests.test_buy_part_type_lines import _RecoverableFixture
# Modules, not classes: a test class imported by name runs its tests here too.
from Tracker.tests import test_reman as reman, test_tool_life as tool


class _Pool(_RecoverableFixture):

    def _pool_part(self, n=1):
        """A recovered housing in stock, off its own donor core."""
        from Tracker.models import HarvestedComponent
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        donor = create_core(
            tenant=self.tenant, core_number=f"DONOR-R4-{n}", core_type=self.core_type,
            fulfilment_mode="EXCHANGE", status="DISASSEMBLED",
            received_date=date.today(), received_by=self.user)
        hc = HarvestedComponent.objects.create(
            tenant=self.tenant, core=donor, component_type=self.housing,
            condition_grade="A", disassembled_by=self.user)
        return accept_component_to_inventory(hc, self.user, transfer_life=False)

    def _resolutions(self, core):
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        return sorted(s.resolution for s in resolve_rebuild_plan(core).slots)


# --- 1: pool parts are assigned, not netted ---------------------------------------------------

class PoolAssignedTests(_Pool):

    def test_four_slots_and_one_pool_part_are_one_pool_and_three_buys(self):
        self.core_line.quantity = Decimal(4)
        self.core_line.save(update_fields=["quantity"])
        core = self._rebuild(cores=1).cores.get()
        self._pool_part()
        self.assertEqual(self._resolutions(core),
                         ["REPLACE_BUY", "REPLACE_BUY", "REPLACE_BUY", "REPLACE_POOL"])

    def test_one_pool_part_across_three_cores_leaves_two_firm_buys(self):
        from Tracker.services.reman.demand import work_order_line_demand
        wo = self._rebuild(cores=3)
        self._pool_part()
        demand = work_order_line_demand(wo, [self.core_line])
        self.assertEqual(demand[self.core_line.id].firm, 2.0)


# --- 2: a fitted part fills its slot --------------------------------------------------------

class FittedFillsTests(_Pool):

    def test_a_fitted_pool_part_fills_its_slot_and_asks_for_nothing(self):
        from Tracker.services.reman.demand import work_order_line_demand
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        from Tracker.services.reman.rebuild_execution import install_component
        wo = self._rebuild(cores=1)
        core = wo.cores.get()
        part = self._pool_part()
        install_component(core, part=part, user=self.user, bom_line=self.core_line)
        [slot] = resolve_rebuild_plan(core).slots
        self.assertEqual((slot.resolution, slot.filled_by), ("REPLACE_POOL", part.ERP_id))
        line = work_order_line_demand(wo, [self.core_line]).get(self.core_line.id)
        self.assertEqual(line.firm if line else 0.0, 0.0)


# --- 3: a line that forbids recovery takes no pool part ---------------------------------------

class NoRecoveryLineTests(_Pool):

    def _forbid(self):
        self.core_line.allow_harvested = False
        self.core_line.save(update_fields=["allow_harvested"])

    def test_the_pool_isnt_offered_on_a_line_that_forbids_recovery(self):
        self._forbid()
        core = self._rebuild(cores=1).cores.get()
        self._pool_part()
        self.assertEqual(self._resolutions(core), ["REPLACE_BUY"])

    def test_install_refuses_a_recovered_part_on_such_a_line(self):
        from Tracker.services.reman.rebuild_execution import install_component
        self._forbid()
        core = self._rebuild(cores=1).cores.get()
        with self.assertRaisesMessage(ValidationError, "recovered part"):
            install_component(core, part=self._pool_part(), user=self.user, bom_line=self.core_line)


# --- 6: a harvested component fits only its own core ------------------------------------------

class HarvestedOwnCoreOnlyTests(_Pool):

    def test_a_harvested_component_isnt_fitted_into_an_unrelated_assembly(self):
        from Tracker.models import HarvestedComponent, Parts
        from Tracker.services.mes.assembly_usage import assert_installable
        donor = self.bank[0]
        hc = HarvestedComponent.objects.create(tenant=self.tenant, core=donor, component_type=self.housing,
                                               condition_grade="A", disassembled_by=self.user)
        unit = Parts.objects.create(tenant=self.tenant, ERP_id="ASM-R4", part_type=self.asm)
        with self.assertRaisesMessage(ValidationError, "Accept it to stock first"):
            assert_installable(unit, component_harvested=hc)


# --- 7, 11: positions --------------------------------------------------------------------------

class SlotPositionTests(_Pool):

    def test_a_positioned_slot_reads_a_scrap_recorded_with_no_position(self):            # 7
        from Tracker.models import HarvestedComponent
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        self.core_line.reference_designator = "N1"
        self.core_line.save(update_fields=["reference_designator"])
        core = self._rebuild(cores=1).cores.get()
        HarvestedComponent.objects.create(tenant=self.tenant, core=core, component_type=self.housing,
                                          condition_grade="SCRAP", is_scrapped=True, position="",
                                          disassembled_by=self.user)
        [slot] = resolve_rebuild_plan(core).slots
        self.assertTrue(slot.finding.startswith("scrapped at the bench"), slot.finding)

    def test_per_designator_lines_get_their_own_positions(self):                         # 11
        from Tracker.models import BOMLine, DisassemblyBOMLine
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        DisassemblyBOMLine.objects.filter(core_type=self.core_type).update(positions=["N1", "N2"])
        BOMLine.objects.create(tenant=self.tenant, bom=self.core_bom, component_type=self.housing,
                               quantity=Decimal(1), source="BUY", line_number=2)
        core = self._rebuild(cores=1).cores.get()
        self.assertEqual(sorted(s.position for s in resolve_rebuild_plan(core).slots), ["N1", "N2"])


# --- 5: reasons don't overflow ----------------------------------------------------------------

class ReasonLengthTests(_Pool):

    def test_a_long_scrap_reason_is_kept(self):
        from Tracker.models import HarvestedComponent
        from Tracker.services.reman.harvested_component import scrap_component
        hc = HarvestedComponent.objects.create(tenant=self.tenant, core=self.bank[0],
                                               component_type=self.housing, condition_grade="A",
                                               disassembled_by=self.user)
        scrap_component(hc, self.user, reason="Crack " * 60)
        hc.refresh_from_db()
        self.assertEqual(len(hc.scrap_reason), 360)

    def test_an_over_long_reason_is_a_validation_message(self):
        from Tracker.serializers.reman import HarvestedComponentScrapSerializer
        s = HarvestedComponentScrapSerializer(data={"reason": "x" * 2001})
        self.assertFalse(s.is_valid())
        self.assertIn("under 2000", str(s.errors["reason"][0]))


# --- 4: routing reads the untrimmed slots ------------------------------------------------------

class RaisedCodesUntrimmedTests(reman.RepairRoutingTests):

    def test_a_finding_on_a_slot_consumed_at_an_unexpected_repair_still_raises_its_code(self):
        from Tracker.models import BOMLine
        from Tracker.services.reman.repair_routing import raised_codes
        # The nozzle line is consumed at Replace, which a RECONDITION finding doesn't
        # expect: the kit drops it, and its finding's code went with it.
        BOMLine.objects.filter(bom__part_type=self.core_type).update(consumed_at_step=self.steps['Replace'])
        self._grade('C')
        self.assertIn('NZL-RECON', raised_codes(self.core))


# --- 8, 10: tool life --------------------------------------------------------------------------

class ToolCaptureAndResetTests(tool.ToolLifeTests):

    def test_a_tool_already_on_the_visit_isnt_refused_at_its_limit(self):                # 8
        from Tracker.services.life_tracking import tool_life
        from Tracker.services.mes.lifecycle import start_execution
        self._limit('parts', 1)
        v = start_execution(self._visit(0), self.user_a)     # on the visit, its last part
        tool_life.capture(v, self.die, 'TOOL')               # captured again: no refusal

    def test_a_reset_clears_the_old_lifes_extension(self):                               # 10
        from Tracker.services.life_tracking.life_tracking import apply_life_override, reset_life_tracking
        from Tracker.services.mes.lifecycle import start_execution
        definition = self._limit('parts', 100)
        start_execution(self._visit(0), self.user_a)
        t = self._tracking(definition)
        apply_life_override(t, hard_limit=Decimal(150), reason="Re-qualified", approved_by=self.user_a)
        reset_life_tracking(t, user=self.user_a, reason="Refurbished")
        t.refresh_from_db()
        self.assertEqual((t.hard_limit_override, t.override_approved_by_id), (None, None))
        self.assertEqual(t.reset_history[-1]['cleared_extension']['hard_limit'], 150.0)


# --- 9: shelf life in years expires on its date (plant clock) ----------------------------------

from Tracker.tests import test_shelf_life_gate as shelf  # noqa: E402


class ShelfLifeOnItsDateTests(shelf.ShelfLifeGateTests):

    def _years_lot(self):
        from Tracker.models.life_tracking import LifeLimitDefinition, PartTypeLifeLimit
        from Tracker.services.life_tracking import shelf_life
        self.tenant.default_timezone = "America/New_York"
        self.tenant.save(update_fields=["default_timezone"])
        definition = LifeLimitDefinition.objects.create(
            tenant=self.tenant, name="Shelf (years)", unit="years", unit_label="Years",
            is_calendar_based=True, hard_limit=Decimal(1))
        PartTypeLifeLimit.objects.create(tenant=self.tenant, part_type=self.pt, definition=definition)
        # 167 days: 0.4572 years, kept as 0.46 — 168 days.
        lot = self._make_lot(material_type=self.pt, manufacture_date=date(2026, 12, 15),
                             expiration_date=date(2027, 5, 31), lot_number="LOT-YR")
        with self._at(datetime(2026, 12, 16, 15, 0, tzinfo=dt_timezone.utc)):
            shelf_life.attach_shelf_life(lot)
        return lot

    def _at(self, moment):
        return mock.patch("django.utils.timezone.now", return_value=moment)

    def test_it_expires_on_its_date_not_a_day_later(self):
        from Tracker.services.life_tracking import shelf_life
        lot = self._years_lot()
        with self._at(datetime(2027, 5, 31, 14, 0, tzinfo=dt_timezone.utc)):   # 10:00 in New York
            self.assertTrue(shelf_life.is_lot_shelf_life_expired(lot))

    def test_the_evening_before_its_still_good_in_new_york(self):
        from Tracker.services.life_tracking import shelf_life
        lot = self._years_lot()
        # 20:00 on 5/30 in New York: already 5/31 in UTC.
        with self._at(datetime(2027, 5, 31, 0, 0, tzinfo=dt_timezone.utc)):
            self.assertFalse(shelf_life.is_lot_shelf_life_expired(lot))


# --- 12: a refused status change is a refusal, not a 500 ---------------------------------------

class StatusRefusalHandlerTests(_Pool):

    def test_the_handler_answers_a_refused_status_change_with_400(self):
        from Tracker.exceptions import custom_exception_handler
        from Tracker.services.mes.part_status import StatusChangeRefused
        response = custom_exception_handler(StatusChangeRefused("P-1 is shipped."), {})
        self.assertEqual((response.status_code if response else None), 400)


# --- the 0371 migration: shelf-life records take their lot's date -----------------------------

class ExpiresOnMigrationTests(TransactionTestCase):

    def test_a_lots_record_takes_the_lots_date(self):
        import uuid
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from Tracker.models import MaterialLot, Tenant
        from Tracker.models.life_tracking import LifeLimitDefinition, LifeTracking
        from Tracker.utils.tenant_context import tenant_context
        tenant = Tenant.objects.create(name="Mig4", slug=f"mig4-{uuid.uuid4().hex[:8]}", tier="PRO")
        with tenant_context(tenant):
            lot = MaterialLot.objects.create(
                tenant=tenant, lot_number="LOT-MIG", received_date=date(2026, 12, 1),
                quantity=Decimal(1), quantity_remaining=Decimal(1), unit_of_measure="EA",
                expiration_date=date(2027, 3, 1))
            definition = LifeLimitDefinition.objects.create(
                tenant=tenant, name="Shelf M", unit="days", unit_label="Days",
                is_calendar_based=True, hard_limit=Decimal(90))
            t, _ = LifeTracking.for_object(lot, definition, reference_date=date(2026, 12, 1))
        try:
            MigrationExecutor(connection).migrate([("Tracker", "0370_reason_fields_text")])
        finally:
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes())
        self.assertEqual(LifeTracking.unscoped.get(pk=t.pk).expires_on, date(2027, 3, 1))
