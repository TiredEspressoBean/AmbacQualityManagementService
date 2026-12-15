"""Reman hunt round 3 — 2026-12-15 (batch 34). Each test failed on the code before its
fix.

User ruling (12/15): a repeat repair runs once per FINDING — each finding that raises a
code gets its own pass through the branch.
"""
from types import SimpleNamespace

from Tracker.tests.test_buy_part_type_lines import _RecoverableFixture
from Tracker.tests.test_reman import RepairRoutingTests
from Tracker.tests.test_tool_life import ToolLifeTests


# --- 1, 2, 10: what's done, what's owed, what needs approval --------------------------------

class RepairsDoneAndOwedTests(RepairRoutingTests):

    def _done_hone(self):
        from Tracker.models import StepExecution
        StepExecution.objects.create(tenant=self.tenant_a, part=self.core.part,
                                     step=self.steps['Hone'], visit_number=1, status='COMPLETED')

    def _at(self, name):
        from Tracker.models import Parts
        Parts.objects.filter(pk=self.core.part_id).update(step=self.steps[name])
        self.core.part.refresh_from_db()

    def test_a_done_repair_isnt_asked_about(self):                                    # 1
        from Tracker.services.reman.repair_routing import codes_needing_approval
        self._grade('C')                       # NZL-RECON, pre-approved at Check
        self._done_hone()
        self._at('Assemble')                   # past Check, the repair done
        self.assertEqual(codes_needing_approval(self.core), [])

    def test_a_second_finding_gets_its_own_pass(self):                                # 2
        from decimal import Decimal
        from Tracker.models import BOMLine, HarvestedComponent
        from Tracker.services.reman.repair_routing import repair_route
        BOMLine.objects.filter(bom__part_type=self.core_type).update(quantity=Decimal(2))
        HarvestedComponent.objects.create(tenant=self.tenant_a, core=self.core,
                                          component_type=self.nozzle, condition_grade='C',
                                          disassembled_by=self.user_a)
        self._grade('C')                       # two grade-C nozzles: two findings
        self._done_hone()                      # one pass done
        self._at('Check')
        self.assertEqual(repair_route(self.core.part, self.steps['Check']), self.steps['Hone'])

    def test_a_passed_pre_approving_check_needs_approval_in_the_plan(self):          # 10
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        from Tracker.services.reman.scope import resolve_scope
        self._grade('C')
        self._at('Assemble')                   # Check (which pre-approves it) is behind
        [hone] = [r for r in resolve_scope(self.core, resolve_rebuild_plan(self.core).slots)
                  .expected_repairs if r.code == 'NZL-RECON']
        self.assertTrue(hone.needs_approval)


# --- 4, 5: putting a core back to work reopens only what it should --------------------------

class BackToWorkTests(RepairRoutingTests):

    def _rebuilt_closing_the_order(self):
        from Tracker.services.reman.rebuild_execution import complete_rebuild, install_component
        usage = install_component(self.core, harvested=self.hc, user=self.user_a)
        complete_rebuild(self.core, self.user_a)
        self.wo.refresh_from_db()
        self.assertEqual(self.wo.auto_closed_by_id, self.core.part_id)
        return usage

    def test_removing_a_component_from_a_finished_unit_reopens_its_order(self):      # 4
        from Tracker.services.mes.assembly_usage import remove_assembly_usage
        usage = self._rebuilt_closing_the_order()
        remove_assembly_usage(usage, self.user_a, reason="Wrong nozzle")
        self.wo.refresh_from_db()
        self.assertEqual((self.wo.workorder_status, self.wo.auto_closed_by_id), ('IN_PROGRESS', None))

    def test_reopening_back_to_an_ended_stage_leaves_the_order_closed(self):         # 5
        from Tracker.services.reman.core import reopen_core
        self._rebuilt_closing_the_order()
        self.core.refresh_from_db()
        self.core.status = 'RETURNED'
        self.core.save()
        status_before, completed_before = self.wo.workorder_status, self.wo.true_completion
        reopen_core(self.core, self.user_a, "Not shipped after all")
        self.wo.refresh_from_db()
        from Tracker.models import RecordEdit
        # Not reopened at all — no "Reopened" record, its own completion kept (the
        # cascade re-closed it, so the status alone can't tell).
        self.assertEqual((self.wo.workorder_status, self.wo.true_completion),
                         (status_before, completed_before))
        self.assertFalse(RecordEdit.objects.filter(object_id=self.wo.id,
                                                   field_name='workorder_status').exists())


# --- 3, 6, 9, 11, 12: slots, scrap and installs ----------------------------------------------

class SlotsScrapAndInstallTests(_RecoverableFixture):

    def _own(self, core, **kw):
        from Tracker.models import HarvestedComponent
        kw.setdefault("condition_grade", "A")
        return HarvestedComponent.objects.create(tenant=self.tenant, core=core,
                                                 component_type=self.housing,
                                                 disassembled_by=self.user, **kw)

    def test_a_fitted_own_reserved_part_still_fills_its_slot(self):                   # 3
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        from Tracker.services.reman.rebuild_execution import install_component
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        part = accept_component_to_inventory(self._own(core), self.user, transfer_life=False)
        install_component(core, part=part, user=self.user)
        [slot] = resolve_rebuild_plan(core).slots
        self.assertEqual(slot.resolution, "REUSE")

    def test_a_fitted_own_component_fills_its_slot_the_same_way(self):                # 3
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        from Tracker.services.reman.rebuild_execution import install_component
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        install_component(core, harvested=self._own(core), user=self.user)
        [slot] = resolve_rebuild_plan(core).slots
        self.assertEqual(slot.resolution, "REUSE")

    def test_scrapping_a_fitted_component_by_hand_takes_it_out(self):                 # 6
        from Tracker.services.reman.harvested_component import scrap_component
        from Tracker.services.reman.rebuild_execution import install_component
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        hc = self._own(core)
        usage = install_component(core, harvested=hc, user=self.user)
        scrap_component(hc, self.user, reason="Dropped")
        usage.refresh_from_db()
        self.assertIsNotNone(usage.removed_at)

    def test_a_designator_slot_takes_the_units_unpositioned_component(self):          # 9
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        self.core_line.reference_designator = "N1"
        self.core_line.save(update_fields=["reference_designator"])
        core = self._rebuild(cores=1).cores.get()
        self._own(core, position="")
        [slot] = resolve_rebuild_plan(core).slots
        self.assertEqual((slot.position, slot.resolution), ("N1", "REUSE"))

    def test_a_part_not_in_stock_isnt_fitted(self):                                   # 11
        from django.core.exceptions import ValidationError
        from Tracker.models import Parts
        part = self._accept_recovered_housing()
        Parts.objects.filter(pk=part.pk).update(part_status="SCRAPPED")
        core = self._rebuild(cores=1).cores.get()
        with self.assertRaises(ValidationError):
            from Tracker.services.reman.rebuild_execution import install_component
            install_component(core, part=part, user=self.user)

    def test_a_pool_part_isnt_fitted_to_a_customers_own_unit(self):                   # 11
        from django.core.exceptions import ValidationError
        from Tracker.services.reman.rebuild_execution import install_component
        part = self._accept_recovered_housing()        # an exchange donor's: unreserved
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        with self.assertRaises(ValidationError):
            install_component(core, part=part, user=self.user)

    def test_a_returned_core_isnt_scrapped(self):                                     # 12
        from Tracker.models import Core
        from Tracker.services.reman.core import scrap_core
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        Core.objects.filter(pk=core.pk).update(status="RETURNED")
        core.refresh_from_db()
        with self.assertRaises(ValueError):
            scrap_core(core, reason="Mistake")


# --- 7, 8: an extension through a revised limit ----------------------------------------------

class ExtensionThroughRevisionTests(ToolLifeTests):

    def _revise(self, definition, hard):
        from decimal import Decimal
        from Tracker.models.life_tracking import LifeLimitDefinition
        LifeLimitDefinition.objects.filter(pk=definition.pk).update(is_current_version=False)
        return LifeLimitDefinition.objects.create(
            tenant=self.tenant_a, name=definition.name, unit=definition.unit,
            unit_label=definition.unit_label, hard_limit=Decimal(hard),
            equipment_type=self.die_type, previous_version=definition, version=2)

    def test_the_approver_carries_with_the_extension(self):                           # 7
        from decimal import Decimal
        from Tracker.services.life_tracking import tool_life
        parts = self._limit('parts', 1)
        tool_life.ensure_trackings(self.die)[0].apply_override(
            hard_limit=Decimal(5), reason="Re-inspected", approved_by=self.user_a)
        self._revise(parts, 1)
        [kept] = tool_life.ensure_trackings(self.die)
        self.assertEqual(kept.override_approved_by_id, self.user_a.id)

    def test_a_pending_extension_lands_on_the_current_limit(self):                    # 8
        from decimal import Decimal
        from Tracker.services.life_tracking import tool_life
        from Tracker.services.life_tracking.extension import decided
        parts = self._limit('parts', 1)
        old = tool_life.ensure_trackings(self.die)[0]
        old.pending_hard_limit = Decimal(7)
        old.save(update_fields=["pending_hard_limit"])
        self._revise(parts, 1)                 # same limit: the approval carries
        tool_life.ensure_trackings(self.die)   # the current version's tracking, already read
        request = SimpleNamespace(reason="Re-inspected", notes="",
                                  get_primary_approver=lambda: self.user_a,
                                  save=lambda **kw: None)
        decided(old, request, True)
        [now] = tool_life.ensure_trackings(self.die)
        self.assertEqual(now.hard_limit_override, Decimal(7))
