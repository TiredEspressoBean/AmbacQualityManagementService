"""Reman hunt round 2 — 2026-12-15 (batch 33). Each test failed on the code before its
fix.

User rulings (12/10, 12/15): a stock part fitted into a unit is INSTALLED, back IN_STOCK
when removed; an approved tool-life extension carries to a revised definition unless the
revision changes the hard limit; only in-service tools count; each authorisation answer
keeps its own declines.
"""
from Tracker.tests.test_buy_part_type_lines import _RecoverableFixture, _TeardownProcessFixture


# --- 1: a part fitted into a unit leaves stock -------------------------------------------

class InstalledLeavesStockTests(_RecoverableFixture):

    def test_removing_it_puts_it_back_in_stock(self):
        from Tracker.services.mes.assembly_usage import remove_assembly_usage
        from Tracker.services.reman.rebuild_execution import install_component
        part = self._accept_recovered_housing()
        core = self._rebuild(cores=1).cores.get()
        usage = install_component(core, part=part, user=self.user)
        part.refresh_from_db()
        self.assertEqual(part.part_status, "INSTALLED")
        remove_assembly_usage(usage, self.user, reason="Wrong housing")
        part.refresh_from_db()
        self.assertEqual(part.part_status, "IN_STOCK")

    def test_fitting_one_through_the_api_takes_it_out_of_stock(self):
        from rest_framework.test import APIClient
        part = self._accept_recovered_housing()
        core = self._rebuild(cores=1).cores.get()
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        client = APIClient()
        client.force_authenticate(user=self.user)
        client.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))
        resp = client.post("/api/AssemblyUsages/", {
            "assembly": str(core.part_id), "component": str(part.id), "quantity": "1"},
            format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        part.refresh_from_db()
        self.assertEqual(part.part_status, "INSTALLED")


# --- 2: fitted and accepted are exclusive -------------------------------------------------

class FittedOrAcceptedTests(_RecoverableFixture):

    def _unit_with_component(self):
        from Tracker.models import HarvestedComponent
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        hc = HarvestedComponent.objects.create(
            tenant=self.tenant, core=core, component_type=self.housing,
            condition_grade="A", disassembled_by=self.user)
        return core, hc

    def test_a_fitted_component_isnt_accepted_to_stock(self):
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        from Tracker.services.reman.rebuild_execution import install_component
        core, hc = self._unit_with_component()
        install_component(core, harvested=hc, user=self.user)
        with self.assertRaisesMessage(ValueError, "already installed in"):
            accept_component_to_inventory(hc, self.user, transfer_life=False)

    def test_an_accepted_component_isnt_fitted_as_the_customers_own(self):
        from django.core.exceptions import ValidationError
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        from Tracker.services.reman.rebuild_execution import install_component
        core, hc = self._unit_with_component()
        accept_component_to_inventory(hc, self.user, transfer_life=False)
        hc.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, "accepted to stock"):
            install_component(core, harvested=hc, user=self.user)

    def test_an_accepted_component_isnt_offered_as_from_this_unit(self):
        # An exchange unit's: accepted unreserved, it's pool stock now. (A repair-and-
        # return unit's stays its own, as its reserved part — ReservedOwnPartTests.)
        from Tracker.models import HarvestedComponent
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        from Tracker.services.reman.rebuild import _harvested_by_position
        core = self._rebuild(cores=1).cores.get()
        hc = HarvestedComponent.objects.create(
            tenant=self.tenant, core=core, component_type=self.housing,
            condition_grade="A", disassembled_by=self.user)
        accept_component_to_inventory(hc, self.user, transfer_life=False)
        by_position, loose = _harvested_by_position(core)
        self.assertEqual((by_position, loose), ({}, {}))


# --- 3: a teardown runs the default process's version in force ----------------------------

class TeardownInForceTests(_TeardownProcessFixture):

    def test_the_defaults_superseded_version_isnt_used(self):
        from Tracker.models import Processes
        from Tracker.services.reman.teardown import _resolve_teardown_process
        self.core_type.default_disassembly_process = self.dis_proc
        self.core_type.save(update_fields=["default_disassembly_process"])
        v2 = Processes.objects.create(
            tenant=self.tenant, name="Teardown", part_type=self.core_type, status="APPROVED",
            is_current_version=True, is_disassembly=True, previous_version=self.dis_proc,
            version=2)
        Processes.objects.filter(pk=self.dis_proc.pk).update(archived=True, is_current_version=False)
        self.core_type.refresh_from_db()
        self.assertEqual(_resolve_teardown_process(self.core_type, None).pk, v2.pk)


# --- 4: an override is for one slot ---------------------------------------------------------

class OverridePerSlotTests(_RecoverableFixture):

    def test_overriding_the_missing_nozzle_leaves_the_other_three(self):
        from decimal import Decimal
        from Tracker.models import HarvestedComponent, RebuildSlotOverride
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        self.core_line.quantity = Decimal(4)
        self.core_line.save(update_fields=["quantity"])
        core = self._rebuild(cores=1).cores.get()
        for _ in range(3):
            HarvestedComponent.objects.create(tenant=self.tenant, core=core,
                                              component_type=self.housing,
                                              condition_grade="A", disassembled_by=self.user)
        before = resolve_rebuild_plan(core).slots
        self.assertEqual([s.resolution for s in before].count("REUSE"), 3)
        missing = next(s for s in before if s.resolution != "REUSE")
        has_slot = any(f.name == "slot" for f in RebuildSlotOverride._meta.fields)
        RebuildSlotOverride.objects.create(
            tenant=self.tenant, core=core, bom_line=self.core_line, position="",
            resolution="RECONDITION", reason="Customer supplied one",
            **({"slot": missing.slot} if has_slot else {}))
        after = resolve_rebuild_plan(core).slots
        self.assertEqual([s.resolution for s in after].count("REUSE"), 3)
        self.assertEqual([s.resolution for s in after].count("RECONDITION"), 1)


# --- 5, 6, 10: tool life ----------------------------------------------------------------

from Tracker.tests.test_tool_life import ToolLifeTests  # noqa: E402


class ToolLifeRound2Tests(ToolLifeTests):

    def _revise(self, definition, hard):
        from decimal import Decimal
        from Tracker.models.life_tracking import LifeLimitDefinition
        LifeLimitDefinition.objects.filter(pk=definition.pk).update(is_current_version=False)
        return LifeLimitDefinition.objects.create(
            tenant=self.tenant_a, name=definition.name, unit=definition.unit,
            unit_label=definition.unit_label, hard_limit=Decimal(hard),
            equipment_type=self.die_type, previous_version=definition, version=2)

    def test_a_revised_limit_still_sees_the_tool_worn_out(self):                     # 5
        from Tracker.services.mes.gates import StartRefused
        from Tracker.services.mes.lifecycle import start_execution
        parts = self._limit('parts', 1)
        start_execution(self._visit(0), self.user_a)        # at its limit
        self._revise(parts, 1)
        with self.assertRaises(StartRefused):
            start_execution(self._visit(1), self.user_a)

    def test_an_extension_carries_unless_the_limit_was_revised(self):                # 5 ruling
        from decimal import Decimal
        from Tracker.services.life_tracking import tool_life
        parts = self._limit('parts', 1)
        tool_life.ensure_trackings(self.die)[0].apply_override(
            hard_limit=Decimal(5), reason="Re-inspected", approved_by=self.user_a)
        same = self._revise(parts, 1)
        [kept] = tool_life.ensure_trackings(self.die)
        self.assertEqual((kept.definition_id, kept.hard_limit_override), (same.id, Decimal(5)))
        changed = self._revise(same, 3)
        [lapsed] = tool_life.ensure_trackings(self.die)
        self.assertEqual((lapsed.definition_id, lapsed.hard_limit_override), (changed.id, None))

    def test_a_takeover_doesnt_count_the_tools_again(self):                          # 6
        from decimal import Decimal
        from Tracker.models import StepExecution
        from Tracker.services.life_tracking import tool_life
        from Tracker.services.mes.lifecycle import start_execution
        parts = self._limit('parts', 100)
        v = start_execution(self._visit(0), self.user_a)
        tool_life.on_start(StepExecution.objects.get(pk=v.pk))   # a takeover re-runs it
        self.assertEqual(self._tracking(parts).accumulated, Decimal(1))

    def test_an_out_of_service_tool_doesnt_count(self):                              # 10
        from Tracker.services.mes.gates import StartRefused
        from Tracker.services.mes.lifecycle import start_execution
        self._limit('parts', 100)
        self.die.status = 'OUT_OF_SERVICE'
        self.die.save(update_fields=['status'])
        with self.assertRaises(StartRefused):
            start_execution(self._visit(0), self.user_a)


# --- 12: a positioned slot reads only its own position's scrap -----------------------------

class PositionedScrapTests(_RecoverableFixture):

    def test_a_bore_doesnt_claim_another_bores_crack(self):
        from decimal import Decimal
        from Tracker.models import DisassemblyBOMLine, HarvestedComponent
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        DisassemblyBOMLine.objects.filter(core_type=self.core_type).update(positions=["P1", "P2"])
        self.core_line.quantity = Decimal(2)
        self.core_line.save(update_fields=["quantity"])
        core = self._rebuild(cores=1).cores.get()
        HarvestedComponent.objects.create(tenant=self.tenant, core=core, component_type=self.housing,
                                          position="P2", condition_grade="SCRAP", is_scrapped=True,
                                          disassembled_by=self.user)
        findings = {s.position: s.finding for s in resolve_rebuild_plan(core).slots}
        self.assertTrue(findings["P2"].startswith("scrapped at the bench"), findings)
        self.assertEqual(findings["P1"], "not recovered from this unit")


# --- 8, 9, 13, 14, 15, 16: a customer's unit through its authorisation ----------------------

from Tracker.tests.test_reman import RepairRoutingTests  # noqa: E402


class AuthorisationRound2Tests(RepairRoutingTests):

    def _waiting_at_check(self):
        """At Check with NZL-RECON raised and not pre-approved: waiting on the customer."""
        self.hone_edge.pre_approved = False
        self.hone_edge.save(update_fields=['pre_approved'])
        self._grade('C')
        self._advance()                        # → Check

    def test_declining_closes_the_units_visit(self):                                 # 8
        from Tracker.models import StepExecution
        from Tracker.services.reman.release import record_authorisation, request_authorisation
        self._waiting_at_check()
        core, _ = request_authorisation(self.core, self.user_a)
        record_authorisation(core, approved=False, user=self.user_a)
        self.assertFalse(StepExecution.objects.filter(part=self.core.part,
                                                      exited_at__isnull=True).exists())

    def test_a_correction_keeps_an_earlier_rounds_declines(self):                     # 9
        from decimal import Decimal
        from Tracker.models import BOMLine, HarvestedComponent, RepairCode
        from Tracker.services.reman.release import (
            correct_authorisation, record_authorisation, request_authorisation)
        BOMLine.objects.filter(bom__part_type=self.core_type).update(quantity=Decimal(2))
        RepairCode.objects.filter(pk__in=[self.recon.pk, self.replace.pk]).update(required=False)
        hc2 = HarvestedComponent.objects.create(tenant=self.tenant_a, core=self.core,
                                                component_type=self.nozzle, condition_grade='A',
                                                disassembled_by=self.user_a)
        self._waiting_at_check()
        # Round 1: the customer declines the recondition (optional), rebuilt without it.
        core, _ = request_authorisation(self.core, self.user_a)
        core = record_authorisation(core, approved=True, user=self.user_a,
                                    declined_codes=['NZL-RECON'])
        # Round 2: the second nozzle is scrapped; they approve its replacement.
        HarvestedComponent.objects.filter(pk=hc2.pk).update(condition_grade='SCRAP', is_scrapped=True)
        core.refresh_from_db()
        core, asked = request_authorisation(core, self.user_a)
        self.assertEqual(asked, ['NZL-REPLACE'])
        core = record_authorisation(core, approved=True, user=self.user_a)
        # Round 2's answer corrected to a decline, then back: round 1's decline stands.
        core = correct_authorisation(core, False, self.user_a, "Their email said no")
        self.assertIn('NZL-RECON', core.declined_repair_codes)
        core = correct_authorisation(core, True, self.user_a, "Called back: yes")
        self.assertIn('NZL-RECON', core.declined_repair_codes)
        self.assertNotIn('NZL-RECON', core.approved_repair_codes)

    def test_a_check_already_passed_doesnt_pre_approve(self):                         # 13
        from Tracker.models import StepEdge
        from Tracker.models.mes_lite import EdgeType
        from Tracker.services.reman.repair_routing import codes_needing_approval
        self.hone_edge.pre_approved = False
        self.hone_edge.save(update_fields=['pre_approved'])
        # NZL-RECON is pre-approved only at Clean, which the unit is about to pass.
        StepEdge.objects.create(process=self.process, from_step=self.steps['Clean'],
                                to_step=self.steps['Hone'], edge_type=EdgeType.ALTERNATE,
                                pre_approved=True)
        self._advance()                        # Clean → Check, nothing raised yet
        self._grade('C')                       # found at Check
        self.assertEqual(codes_needing_approval(self.core), ['NZL-RECON'])
        with self.assertRaisesMessage(ValueError, "the customer's answer"):
            self._advance()
        self.assertEqual(self.core.part.step.name, 'Check')

    def test_a_part_reserved_to_one_unit_isnt_fitted_to_another_on_its_order(self):  # 14
        from django.core.exceptions import ValidationError
        from Tracker.models import Parts
        from Tracker.services.reman.rebuild_execution import install_component
        other = self._core('CORE-RR-2', 'REPAIR_RETURN', step='Check')
        theirs = Parts.objects.create(tenant=self.tenant_a, ERP_id='NOZ-RES', part_type=self.nozzle,
                                      part_status='IN_STOCK', reserved_for_core=self.core)
        with self.assertRaises(ValidationError):
            install_component(other, part=theirs, user=self.user_a)

    def test_a_disassembled_unit_isnt_sent_for_authorisation(self):                   # 15
        from django.core.exceptions import ValidationError
        from Tracker.services.reman.release import request_authorisation
        self.hone_edge.pre_approved = False
        self.hone_edge.save(update_fields=['pre_approved'])
        self._grade('C')
        torn = self._core('CORE-RR-3', 'REPAIR_RETURN', step='Grade', status='DISASSEMBLED')
        from Tracker.models import HarvestedComponent
        HarvestedComponent.objects.create(tenant=self.tenant_a, core=torn, component_type=self.nozzle,
                                          condition_grade='C', disassembled_by=self.user_a)
        with self.assertRaisesMessage(ValidationError, "Release it into rebuild first"):
            request_authorisation(torn, self.user_a)

    def test_a_declined_unit_keeps_its_quarantine(self):                              # 16
        from Tracker.models import Parts
        from Tracker.services.reman.release import record_authorisation, request_authorisation
        self._waiting_at_check()
        core, _ = request_authorisation(self.core, self.user_a)
        Parts.objects.filter(pk=core.part_id).update(part_status='QUARANTINED')
        core.part.refresh_from_db()
        record_authorisation(core, approved=False, user=self.user_a)
        core.part.refresh_from_db()
        self.assertEqual(core.part.part_status, 'QUARANTINED')


# --- 11: voiding a capture judges its own finding -----------------------------------------

from Tracker.tests.test_dwi_hunt2_1209 import _Teardown  # noqa: E402


class CaptureVoidOwnFindingTests(_Teardown):

    def test_a_teardown_with_a_finding_raised_since_isnt_voided(self):
        from django.core.exceptions import ValidationError
        from Tracker.services.qms.report_supersede import void_completion
        from Tracker.services.reman.findings import record_finding
        completion = self._capture()
        record_finding(self._live().get(), grade="C", finding="Pitted seat", user=self.user_a)
        with self.assertRaises(ValidationError):
            void_completion(completion, self.user_a, "wrong grade")

    def test_voiding_an_old_finding_capture_leaves_a_newer_pending_one(self):
        from django.core.exceptions import ValidationError
        from Tracker.models import Substep, SubstepCompletion, SubstepResponse
        from Tracker.services.reman.capture_void import retract_capture
        from Tracker.services.reman.findings import dismiss_finding, record_finding
        self._capture()
        hc = self._live().get()
        record_finding(hc, grade="C", finding="Pitted seat", user=self.user_a)
        hc.refresh_from_db()
        first_at = hc.proposed_at.isoformat()
        sub2 = Substep.objects.create(tenant=self.tenant_a, step=self.step, order=2, title="Findings")
        SubstepResponse.objects.create(
            tenant=self.tenant_a, step_execution=self.se, substep=sub2, node_id=self.NODE,
            kind="rebuild_finding", responded_by=self.user_a,
            value_json={"rows": [{"harvested_id": str(hc.id), "grade": "C",
                                  "finding": "Pitted seat"}],
                        "harvested_component_ids": [str(hc.id)], "applied_component_ids": [],
                        "proposed_at": {str(hc.id): first_at}})
        old = SubstepCompletion.objects.create(tenant=self.tenant_a, step_execution=self.se,
                                               substep=sub2, completed_by=self.user_a)
        dismiss_finding(hc, user=self.user_a, reason="Within tolerance")
        record_finding(hc, grade="SCRAP", finding="Cracked tip", user=self.user_a)   # a newer one
        with self.assertRaises(ValidationError):
            retract_capture(old, self.user_a, "wrong")
        hc.refresh_from_db()
        self.assertEqual(hc.proposed_grade, "SCRAP")


# --- 7 (held for the ruling): a SCRAP finding on a fitted or accepted component ---------------

class ScrapFindingOnATakenComponentTests(_RecoverableFixture):
    """User ruling 2026-12-15: on the floor, a SCRAP finding takes the component out (on
    the as-built) and scraps it and any stock part it became; a unit that has gone
    refuses with an RMA pointer."""

    def _fitted(self, mode="REPAIR_RETURN"):
        from Tracker.models import HarvestedComponent
        from Tracker.services.reman.rebuild_execution import install_component
        core = self._rebuild(cores=1, mode=mode).cores.get()
        hc = HarvestedComponent.objects.create(tenant=self.tenant, core=core,
                                               component_type=self.housing, condition_grade="A",
                                               disassembled_by=self.user)
        return core, hc, install_component(core, harvested=hc, user=self.user)

    def test_scrapping_a_fitted_component_reopens_its_slot(self):
        from Tracker.services.reman.findings import apply_finding, record_finding
        core, hc, usage = self._fitted()
        record_finding(hc, grade="SCRAP", finding="Cracked after fitting", user=self.user)
        apply_finding(hc, user=self.user)
        usage.refresh_from_db()
        hc.refresh_from_db()
        self.assertIsNotNone(usage.removed_at)   # the as-built shows it came out
        self.assertIn("Cracked after fitting", usage.removal_reason)
        self.assertTrue(hc.is_scrapped)

    def test_a_unit_that_has_gone_refuses_with_an_rma_pointer(self):
        from django.core.exceptions import ValidationError
        from Tracker.models import Core
        from Tracker.services.reman.findings import apply_finding, record_finding
        core, hc, usage = self._fitted()
        Core.objects.filter(pk=core.pk).update(status="RETURNED")
        record_finding(hc, grade="SCRAP", finding="Cracked in service", user=self.user)
        with self.assertRaisesMessage(ValidationError, "raise an RMA"):
            apply_finding(hc, user=self.user)
        usage.refresh_from_db()
        self.assertIsNone(usage.removed_at)

    def test_scrapping_an_accepted_component_scraps_its_stock_part(self):
        from Tracker.models import HarvestedComponent
        from Tracker.services.reman.findings import apply_finding, record_finding
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        core = self._rebuild(cores=1).cores.get()
        hc = HarvestedComponent.objects.create(tenant=self.tenant, core=core,
                                               component_type=self.housing, condition_grade="A",
                                               disassembled_by=self.user)
        part = accept_component_to_inventory(hc, self.user, transfer_life=False)
        hc.refresh_from_db()
        record_finding(hc, grade="SCRAP", finding="Crack found on re-inspection", user=self.user)
        apply_finding(hc, user=self.user)
        part.refresh_from_db()
        self.assertEqual(part.part_status, "SCRAPPED")


# --- 2 follow-up: a repair-and-return unit's own part, accepted and reserved -----------------

class ReservedOwnPartTests(_RecoverableFixture):

    def test_its_own_reserved_part_plans_as_reuse_and_installs(self):
        from Tracker.models import HarvestedComponent
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        from Tracker.services.reman.rebuild_execution import install_component
        core = self._rebuild(cores=1, mode="REPAIR_RETURN").cores.get()
        hc = HarvestedComponent.objects.create(tenant=self.tenant, core=core,
                                               component_type=self.housing, condition_grade="A",
                                               disassembled_by=self.user)
        part = accept_component_to_inventory(hc, self.user, transfer_life=False)
        self.assertEqual(part.reserved_for_core_id, core.pk)
        [slot] = resolve_rebuild_plan(core).slots
        self.assertEqual(slot.resolution, "REUSE")
        own = next(c for c in slot.candidates if c.kind == "RESERVED_THIS_CORE")
        self.assertEqual(own.id, str(part.id))
        install_component(core, part=part, user=self.user)
        part.refresh_from_db()
        self.assertEqual(part.part_status, "INSTALLED")
