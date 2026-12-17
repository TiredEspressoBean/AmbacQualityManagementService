"""Reman round 6 (closing) — 2026-12-17 (batch 52). Each test failed on the code before
its change (batch 51's, 9059d068).

User ruling (12/17): an approval covers the findings on the request; a later finding of
the same code goes on a new request, unless the answer said it covers later findings.
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.utils import timezone

from Tracker.tests.test_reman_r4_1216 import _Pool
# Modules, not classes: a test class imported by name runs its tests here too.
from Tracker.tests import test_reman as reman, test_tool_life as tool


class _PoolRoute(_Pool):

    def _repair_node(self):
        """A Repair node on the rebuild's route that no finding here expects."""
        from Tracker.models import ProcessStep, RepairCode, Steps
        code = RepairCode.objects.create(tenant=self.tenant, code="HSG-HONE", name="Hone housing",
                                         component_type=self.housing, trigger="RECONDITION")
        step = Steps.objects.create(tenant=self.tenant, part_type=self.core_type, name="Hone",
                                    step_type="REPAIR", repair_code=code)
        ProcessStep.objects.create(process=self.reman_proc, step=step, order=9)
        return step


# --- 1: rebuild starts after the teardown segment ----------------------------------------------

class RebuildStartTests(_PoolRoute):

    def test_a_teardown_closed_by_hand_mid_route_starts_rebuild_after_the_segment(self):
        from Tracker.models import Parts, ProcessStep, StepEdge, Steps
        from Tracker.models.mes_lite import EdgeType
        from Tracker.services.reman.core import override_teardown_completion
        from Tracker.services.reman.release import release_core_to_rebuild
        steps = {}
        for i, (name, terminal) in enumerate([("Strip", False), ("Grade", True), ("Build", False)], 1):
            steps[name] = Steps.objects.create(tenant=self.tenant, part_type=self.core_type, name=name,
                                               is_terminal=terminal)
            ProcessStep.objects.create(process=self.reman_proc, step=steps[name], order=i,
                                       is_entry_point=(i == 1))
        for a, b in [("Strip", "Grade"), ("Grade", "Build")]:
            StepEdge.objects.create(process=self.reman_proc, from_step=steps[a], to_step=steps[b],
                                    edge_type=EdgeType.DEFAULT)
        core = self._rebuild(cores=1, status="IN_DISASSEMBLY").cores.get()
        Parts.objects.filter(pk=core.part_id).update(step=steps["Strip"])
        core.refresh_from_db()
        override_teardown_completion(core, self.user, "Stripped on the bench, no route")
        core.refresh_from_db()
        release_core_to_rebuild(core, self.user)
        self.assertEqual(Parts.objects.get(pk=core.part_id).step_id, steps["Build"].pk)


# --- 4, 5, 6, 7, 8: pool claims and the kit -----------------------------------------------------

class PoolAndKitTests(_PoolRoute):

    def test_one_pool_part_is_claimed_once_across_work_orders(self):                  # 4
        self._rebuild(cores=1)
        self._rebuild(cores=1)
        self._pool_part()
        self.assertEqual((self._housing() or {}).get('qty_short'), 1)

    def test_an_override_to_the_pool_is_refused_on_a_customers_unit(self):            # 5
        from Tracker.services.reman.rebuild import override_refusal
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        self.assertIn("its own parts", override_refusal(core, self.core_line, "REPLACE_POOL") or "")

    def test_an_override_to_the_pool_claims_its_part(self):                           # 5
        from Tracker.models import HarvestedComponent, RebuildSlotOverride
        from Tracker.services.reman.demand import work_order_line_demand
        wo = self._rebuild(cores=2)
        first = wo.cores.order_by('core_number').first()
        HarvestedComponent.objects.create(tenant=self.tenant, core=first, component_type=self.housing,
                                          condition_grade="A", disassembled_by=self.user)
        RebuildSlotOverride.objects.create(tenant=self.tenant, core=first, bom_line=self.core_line,
                                           position="", slot=1, resolution="REPLACE_POOL",
                                           reason="Keep the original for the museum")
        self._pool_part()
        demand = work_order_line_demand(wo, [self.core_line])
        self.assertEqual(demand[self.core_line.id].firm, 1.0)    # the other unit buys

    def test_a_slot_trimmed_from_the_kit_gives_its_pool_claim_back(self):             # 6
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        self.core_line.consumed_at_step = self._repair_node()
        self.core_line.save(update_fields=["consumed_at_step"])
        core = self._rebuild(cores=1).cores.get()
        part = self._pool_part()
        taken = set()
        resolve_rebuild_plan(core, pool_taken=taken)
        self.assertNotIn(str(part.pk), taken)

    def test_raw_material_at_an_unexpected_repair_isnt_demand(self):                  # 7
        from Tracker.models import BOMLine, Material
        from Tracker.services.reman.demand import work_order_line_demand
        paste = Material.objects.create(tenant=self.tenant, name="Lapping paste")
        line = BOMLine.objects.create(tenant=self.tenant, bom=self.core_bom, material=paste,
                                      quantity=Decimal(2), source="BUY", line_number=2,
                                      consumed_at_step=self._repair_node())
        wo = self._rebuild(cores=1)
        self.assertNotIn(line.id, work_order_line_demand(wo, [line]))

    def test_an_own_part_on_a_line_without_recovery_is_bought_new(self):              # 8
        from Tracker.models import HarvestedComponent
        self.core_line.allow_harvested = False
        self.core_line.save(update_fields=["allow_harvested"])
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        HarvestedComponent.objects.create(tenant=self.tenant, core=core, component_type=self.housing,
                                          condition_grade="A", disassembled_by=self.user)
        self.assertEqual(self._resolutions(core), ["REPLACE_BUY"])


# --- 2: an extension lapses across a revision of its limit --------------------------------------

class ExtensionAcrossRevisionTests(tool.ToolLifeTests):

    def test_a_reset_of_the_new_versions_row_lapses_a_request_on_the_old(self):
        from Tracker.services.life_tracking import tool_life
        from Tracker.services.life_tracking.extension import request_extension
        from Tracker.services.life_tracking.life_tracking import reset_life_tracking
        from Tracker.services.mes.lifecycle import start_execution
        definition = self._limit('parts', 100)
        start_execution(self._visit(0), self.user_a)
        old = self._tracking(definition)
        request = request_extension(old, self.user_a, hard_limit=150, reason="Re-qualified on the bench")
        new_def = definition.create_new_version(user=self.user_a, change_description="re-issued")
        new_row = next(t for t in tool_life.ensure_trackings(self.die) if t.definition_id == new_def.pk)
        reset_life_tracking(new_row, user=self.user_a, reason="Refurbished")
        request.refresh_from_db()
        self.assertEqual(request.status, "CANCELLED")


# --- 3, 9, 10: authorisation --------------------------------------------------------------------

class AuthorisationTests(reman.RepairRoutingTests):

    def test_the_scope_sheet_keeps_a_repair_added_since(self):                        # 3
        from Tracker.services.reman.release import over_and_above_scope, request_authorisation
        with mock.patch("Tracker.services.reman.repair_routing.codes_needing_approval",
                        return_value=['NZL-REPLACE']):
            request_authorisation(self.core)
        self.core.refresh_from_db()
        with mock.patch("Tracker.services.reman.repair_routing.codes_needing_approval",
                        return_value=['NZL-REPLACE', 'NZL-RECON']):
            scope = over_and_above_scope(self.core)
        added = {line.code: line.added_since for line in scope.lines}
        self.assertEqual(added, {'NZL-REPLACE': False, 'NZL-RECON': True})

    def test_a_pass_before_the_answer_doesnt_block_its_correction(self):              # 9
        from Tracker.models import Core, StepExecution
        from Tracker.services.reman.release import _authorised_repair_started
        visit = StepExecution.objects.create(tenant=self.tenant_a, part=self.core.part,
                                             step=self.steps['Replace'], visit_number=1,
                                             status='COMPLETED')
        StepExecution.objects.filter(pk=visit.pk).update(entered_at=timezone.now() - timedelta(days=2))
        Core.objects.filter(pk=self.core.pk).update(authorisation_codes=['NZL-REPLACE'],
                                                    authorisation_answered_at=timezone.now())
        self.core.refresh_from_db()
        self.assertFalse(_authorised_repair_started(self.core))

    def _two_findings(self):
        from Tracker.models import BOMLine, Core
        BOMLine.objects.filter(bom__part_type=self.core_type).update(quantity=Decimal(2))
        self.hc.is_scrapped = True
        self.hc.save(update_fields=['is_scrapped'])
        Core.objects.filter(pk=self.core.pk).update(approved_repair_codes=['NZL-REPLACE'],
                                                    approved_findings={'NZL-REPLACE': 1})
        self.core.refresh_from_db()

    def test_a_later_finding_of_an_approved_code_needs_its_own_approval(self):        # 10
        from Tracker.services.reman.repair_routing import is_approved
        self._two_findings()
        self.assertFalse(is_approved(self.core, 'NZL-REPLACE', sold=set()))

    def test_covers_later_findings_lets_it_go_ahead(self):                            # 10
        from Tracker.models import Core
        from Tracker.services.reman.repair_routing import is_approved
        self._two_findings()
        Core.objects.filter(pk=self.core.pk).update(authorisation_covers_later=['NZL-REPLACE'])
        self.core.refresh_from_db()
        self.assertTrue(is_approved(self.core, 'NZL-REPLACE', sold=set()))
