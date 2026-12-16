"""Reman round 5 — 2026-12-16 (batch 51). Each test failed on the code before its change
(batch 50's, 41b1d5da).

User rulings (12/16): a pending extension lapses at reset; whole-unit repair codes are
owed once per unit; an approval covers only what was sent.
"""
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core.exceptions import ValidationError

from Tracker.services.reman.core_part import create_core
from Tracker.tests.test_reman_r4_1216 import _Pool
# Modules, not classes: a test class imported by name runs its tests here too.
from Tracker.tests import (test_reman as reman, test_shelf_life_gate as shelf,
                           test_tool_life as tool)


# --- 1, 2, 5: the rebuild plan ---------------------------------------------------------------

class PlanTests(_Pool):

    def test_an_own_part_accepted_unreserved_and_fitted_back_fills_its_slot(self):      # 1
        from Tracker.models import HarvestedComponent
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        from Tracker.services.reman.rebuild_execution import install_component
        core = self._rebuild(cores=1).cores.get()               # exchange: accepted unreserved
        hc = HarvestedComponent.objects.create(tenant=self.tenant, core=core, component_type=self.housing,
                                               condition_grade="A", disassembled_by=self.user)
        part = accept_component_to_inventory(hc, self.user, transfer_life=False)
        self.assertIsNone(part.reserved_for_core_id)
        install_component(core, part=part, user=self.user, bom_line=self.core_line)
        self.assertEqual(self._resolutions(core), ["REUSE"])

    def test_an_override_away_from_the_pool_gives_its_part_back(self):                 # 2
        from Tracker.models import RebuildSlotOverride
        self.core_line.quantity = Decimal(2)
        self.core_line.save(update_fields=["quantity"])
        core = self._rebuild(cores=1).cores.get()
        self._pool_part()
        RebuildSlotOverride.objects.create(tenant=self.tenant, core=core, bom_line=self.core_line,
                                           position="", slot=1, resolution="REPLACE_BUY",
                                           reason="Customer wants new")
        self.assertEqual(self._resolutions(core), ["REPLACE_BUY", "REPLACE_POOL"])

    def test_an_expired_lot_isnt_a_purchased_candidate(self):                          # 5
        from Tracker.models import MaterialLot
        from Tracker.services.reman.rebuild import _purchased_candidates
        MaterialLot.objects.create(tenant=self.tenant, lot_number="HS-EXP", material_type=self.housing,
                                   quantity=Decimal(5), quantity_remaining=Decimal(5),
                                   unit_of_measure="EA", status="ACCEPTED", received_date=date.today(),
                                   expiration_date=date.today() - timedelta(days=1))
        self.assertEqual(_purchased_candidates(self.housing), [])


# --- 3: teardown lead time is the teardown segment ---------------------------------------------

class TeardownLeadTests(_Pool):

    def test_rebuild_steps_and_repair_branches_dont_count(self):
        from Tracker.models import Processes, ProcessStep, StepEdge, Steps
        from Tracker.models.mes_lite import EdgeType
        from Tracker.services.reman.recovery import teardown_lead_days
        proc = Processes.objects.create(tenant=self.tenant, name="Tear+Build", part_type=self.core_type,
                                        status="APPROVED", is_disassembly=True, is_current_version=True)
        spec = [("Strip", 1, False), ("Grade", 1, True), ("Build", 3, False), ("Repair", 5, False)]
        steps = {}
        for i, (name, days, terminal) in enumerate(spec, start=1):
            steps[name] = Steps.objects.create(tenant=self.tenant, part_type=self.core_type, name=name,
                                               expected_duration=timedelta(days=days), is_terminal=terminal)
            ProcessStep.objects.create(process=proc, step=steps[name], order=i, is_entry_point=(i == 1))
        for a, b, kind in [("Strip", "Grade", EdgeType.DEFAULT), ("Grade", "Build", EdgeType.DEFAULT),
                           ("Grade", "Repair", EdgeType.ALTERNATE)]:
            StepEdge.objects.create(process=proc, from_step=steps[a], to_step=steps[b], edge_type=kind)
        self.core_type.default_disassembly_process = proc
        self.core_type.save(update_fields=["default_disassembly_process"])
        self.assertEqual(teardown_lead_days(self.core_type, self.tenant), 2)


# --- 4, 6: tool life ----------------------------------------------------------------------------

class ToolTests(tool.ToolLifeTests):

    def test_capture_doesnt_warn_off_a_superseded_limit(self):                         # 4
        from Tracker.services.life_tracking import tool_life
        from Tracker.services.mes.lifecycle import start_execution
        definition = self._limit('parts', 10, soft=1)
        start_execution(self._visit(0), self.user_a)                # 1 part: WARNING at soft 1
        definition.create_new_version(user=self.user_a, change_description="later warning",
                                      soft_limit=Decimal(5))
        warnings = tool_life.capture(self._visit(1), self.die, 'TOOL')
        self.assertEqual(warnings, [])

    def test_a_reset_lapses_a_pending_extension(self):                                 # 6
        from Tracker.services.life_tracking.extension import request_extension
        from Tracker.services.life_tracking.life_tracking import reset_life_tracking
        from Tracker.services.mes.lifecycle import start_execution
        definition = self._limit('parts', 100)
        start_execution(self._visit(0), self.user_a)
        t = self._tracking(definition)
        request = request_extension(t, self.user_a, hard_limit=150, reason="Re-qualified on the bench")
        reset_life_tracking(t, user=self.user_a, reason="Refurbished")
        request.refresh_from_db()
        t.refresh_from_db()
        self.assertEqual((request.status, t.pending_hard_limit), ("CANCELLED", None))

    def test_an_extension_decided_after_a_reset_isnt_applied(self):                    # 6
        from django.utils import timezone
        from Tracker.services.life_tracking.extension import decided, request_extension
        from Tracker.services.mes.lifecycle import start_execution
        definition = self._limit('parts', 100)
        start_execution(self._visit(0), self.user_a)
        t = self._tracking(definition)
        request = request_extension(t, self.user_a, hard_limit=150, reason="Re-qualified on the bench")
        # Reset after the ask (as recorded in its history), the request still open.
        type(t).objects.filter(pk=t.pk).update(reset_history=[
            {'at': (timezone.now() + timedelta(seconds=1)).isoformat(), 'reason': 'Refurbished'}])
        t.refresh_from_db()
        with mock.patch.object(type(request), "get_primary_approver", return_value=self.user_a):
            decided(t, request, True)
        t.refresh_from_db()
        self.assertIsNone(t.hard_limit_override)


# --- 7, 8: repair codes -------------------------------------------------------------------------

class RepairCodeTests(reman.RepairRoutingTests):

    def test_a_whole_unit_code_is_owed_once_per_unit(self):                            # 7
        from Tracker.models import RepairCode, StepExecution, Steps
        from Tracker.services.reman.repair_routing import owed_codes
        unit_code = RepairCode.objects.create(tenant=self.tenant_a, code='UNIT-RETEST',
                                              name='Retest unit', trigger='RECONDITION')
        retest = Steps.objects.create(tenant=self.tenant_a, part_type=self.core_type, name='Retest',
                                      step_type='REPAIR', repair_code=unit_code)
        StepExecution.objects.create(tenant=self.tenant_a, part=self.core.part, step=retest,
                                     visit_number=1, status='COMPLETED')
        slots = [SimpleNamespace(resolution='RECONDITION', component_type_id=str(self.nozzle.id))] * 2
        self.assertEqual(owed_codes(self.core, raised={'UNIT-RETEST': []}, slots=slots), set())

    def test_an_approval_covers_only_what_was_sent(self):                              # 8
        from Tracker.services.reman.release import record_authorisation, request_authorisation
        with mock.patch("Tracker.services.reman.repair_routing.codes_needing_approval",
                        return_value=['NZL-REPLACE']):
            request_authorisation(self.core)
        self.core.refresh_from_db()
        with mock.patch("Tracker.services.reman.repair_routing.codes_needing_approval",
                        return_value=['NZL-REPLACE', 'NZL-RECON']):   # raised since
            record_authorisation(self.core, True, user=self.user_a)
        self.core.refresh_from_db()
        self.assertEqual(self.core.approved_repair_codes, ['NZL-REPLACE'])


# --- 9: a lot's shelf life extends on the lot ----------------------------------------------------

class ShelfLifeExtensionTests(shelf.ShelfLifeGateTests):

    def test_a_lots_shelf_life_isnt_extended_as_a_tool_limit(self):
        from Tracker.services.life_tracking import shelf_life
        from Tracker.services.life_tracking.extension import request_extension
        lot = self._make_lot(expiration_date=self.today + timedelta(days=30), lot_number="LOT-EXT")
        t = shelf_life.attach_shelf_life(lot)
        with self.assertRaisesMessage(ValidationError, "on the lot"):
            request_extension(t, self.user, hard_limit=999, reason="Re-tested, still good")
