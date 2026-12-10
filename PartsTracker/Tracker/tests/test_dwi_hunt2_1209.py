"""DWI hunt round 2, 2026-12-09 (batch 24). Each test failed on the code before its fix
(the should-stay cases say so).

D1 a report's result sets off its effects when it resolves, not when its row is made;
D2 a void takes back what a reman capture made; D3 a sampled return's verdict is its
plan's; D4 timer / computed captures stored unwrapped; D5 a pre-signed block names its
signer. P1–P6 the plausibles.
"""
from datetime import date
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import SimpleTestCase

from Tracker.models import (
    QualityReports, StepExecution, Substep, SubstepCompletion, SubstepResponse,
)
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_dwi_hunt_1209 import _Dwi
from Tracker.tests.test_outside_process import _OSPFixtureMixin

QR = "Tracker.services.qms.quality_report"


# --- D1: one rule for what a result sets off ----------------------------------------------

class ResolutionEffectsTests(_Dwi):

    def test_a_passed_dwi_inspection_runs_its_pass_effects(self):
        sub = self._substep()
        with mock.patch(f"{QR}.SamplingTriggerManager") as stm, \
                mock.patch(f"{QR}._trigger_sampling_fallback") as gate:
            self._submit(sub, [self._reading(0.5), self._status("PASS")])
        report = self._report(sub)
        self.assertEqual(report.status, "PASS")
        stm.assert_called_with(self.part, "PASS")
        gate.assert_called()
        self.assertIsNotNone(report.resolved_at)

    def test_the_once_per_report_effects_run_once(self):
        from Tracker.services.qms.quality_report import on_report_resolved
        report = QualityReports.objects.create(tenant=self.tenant, part=self.part, step=self.step,
                                               status="PENDING")
        with mock.patch(f"{QR}.SamplingTriggerManager"), \
                mock.patch(f"{QR}._trigger_sampling_fallback"), \
                mock.patch(f"{QR}._apply_fail_consequences") as fail, \
                mock.patch(f"{QR}._update_sampling_analytics") as analytics, \
                mock.patch(f"{QR}._link_sampling_audit_log") as link:
            report.status = "PASS"
            self.assertTrue(on_report_resolved(report, "PENDING"))
            self.assertFalse(on_report_resolved(report, "PASS"))       # no change, no effects
            report.status = "FAIL"
            self.assertTrue(on_report_resolved(report, "PASS"))        # a new result
        self.assertEqual(link.call_count, 1)
        self.assertEqual([c.kwargs["sampled"] for c in analytics.call_args_list], [True, False])
        fail.assert_called_once()

    def test_a_pending_report_sets_nothing_off(self):                       # should stay
        from Tracker.services.qms.quality_report import on_report_resolved
        report = QualityReports.objects.create(tenant=self.tenant, part=self.part, step=self.step,
                                               status="PENDING")
        self.assertFalse(on_report_resolved(report, None))
        report.refresh_from_db()
        self.assertIsNone(report.resolved_at)


class ReportStepNotPartStepTests(_Dwi):
    """P6: the gate and the failure notice read the part's CURRENT step."""

    def test_the_failure_is_the_reports_step(self):
        from Tracker.models import Steps
        from Tracker.services.qms.quality_report import _apply_fail_consequences
        later = Steps.objects.create(tenant=self.tenant, part_type=self.step.part_type, name="Later")
        type(self.part).objects.filter(pk=self.part.pk).update(step=later)
        self.part.refresh_from_db()
        report = QualityReports.objects.create(tenant=self.tenant, part=self.part, step=self.step,
                                               status="FAIL")
        with mock.patch("Tracker.services.qms.quality_gate.gate_ruleset_for_step") as ruleset, \
                mock.patch("Tracker.services.qms.quality_gate.evaluate_step_gate"), \
                mock.patch("Tracker.services.core.notifications.emit") as emit, \
                mock.patch(f"{QR}.SamplingTriggerManager"):
            _apply_fail_consequences(report)
        self.assertEqual(ruleset.call_args.args[0], self.step)
        self.assertEqual(emit.call_args.kwargs["payload"].step_name, self.step.name)


# --- D2: a void takes back what the capture made -----------------------------------------

class _Teardown(TenantTestCase):
    NODE = "abababab-abab-abab-abab-abababababab"

    def setUp(self):
        super().setUp()
        from Tracker.models import (
            PartTypes, Processes, ProcessStep, Steps, WorkOrder, WorkOrderStatus)
        from Tracker.services.reman.core_part import create_core
        self.core_type = PartTypes.objects.create(tenant=self.tenant_a, name="Injector Core",
                                                  ID_prefix="INJ")
        self.nozzle = PartTypes.objects.create(tenant=self.tenant_a, name="Nozzle", ID_prefix="NOZ")
        process = Processes.objects.create(tenant=self.tenant_a, name="Teardown",
                                           part_type=self.core_type)
        self.step = Steps.objects.create(tenant=self.tenant_a, name="Inspect",
                                         part_type=self.core_type)
        ProcessStep.objects.create(process=process, step=self.step, order=1)
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-TD", process=process,
                                      quantity=1, workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.core = create_core(tenant=self.tenant_a, core_number="CORE-D2",
                                core_type=self.core_type, received_date=date.today(),
                                received_by=self.user_a, condition_grade="B",
                                status="IN_DISASSEMBLY", work_order=wo, step=self.step)
        self.se = StepExecution.objects.create(tenant=self.tenant_a, part=self.core.part,
                                               step=self.step, status="IN_PROGRESS")
        self.sub = Substep.objects.create(tenant=self.tenant_a, step=self.step, order=1,
                                          title="Capture components")

    def _capture(self, grade="A"):
        from Tracker.services.dwi.operator_capture import submit_substep
        result = submit_substep(substep=self.sub, step_execution=self.se, user=self.user_a,
                                captures=[{"node_id": self.NODE, "kind": "harvested_components",
                                           "rows": [{"component_type_id": str(self.nozzle.id),
                                                     "condition_grade": grade,
                                                     "position": "Cyl 1"}]}])
        return SubstepCompletion.objects.get(pk=result.completion_id)

    def _live(self):
        return self.core.harvested_components.filter(archived=False)


class VoidTakesBackTheCaptureTests(_Teardown):

    def test_a_recaptured_teardown_has_one_set_of_components(self):
        from Tracker.services.qms.report_supersede import void_completion
        void_completion(self._capture(), self.user_a, "wrong grade")
        self._capture(grade="B")
        self.assertEqual([c.condition_grade for c in self._live()], ["B"])

    def test_a_voided_scrap_isnt_scrapped_twice(self):
        from Tracker.services.qms.report_supersede import void_completion
        void_completion(self._capture(grade="SCRAP"), self.user_a, "it was fine")
        self._capture(grade="SCRAP")
        self.assertEqual(self._live().filter(is_scrapped=True).count(), 1)

    def test_a_component_already_in_stock_refuses_the_void(self):
        from Tracker.services.qms.report_supersede import void_completion
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        completion = self._capture()
        accept_component_to_inventory(self._live().get(), self.user_a)
        with self.assertRaisesRegex(ValidationError, "accepted into stock"):
            void_completion(completion, self.user_a, "wrong grade")
        completion.refresh_from_db()
        self.assertFalse(completion.is_voided)           # nothing changed
        self.assertEqual(self._live().count(), 1)


# --- D3: a sampled return's verdict is its plan's ------------------------------------------

class ReturnVerdictIsThePlansTests(_OSPFixtureMixin, TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.services.mes import outside_process as osp
        self.osp = osp
        self._build_fixtures(n_parts=2)
        self.sub = Substep.objects.create(tenant=self.tenant_a, step=self.osp_step, order=0,
                                          title="Verify hardness", is_inspection_point=True)
        self.shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        self.report = osp.receive_parts_back(self.shipment, self.user_a)

    def test_a_return_with_no_units_inspected_isnt_passed(self):
        from Tracker.services.dwi.operator_capture import submit_substep
        submit_substep(substep=self.sub, step_execution=self.osp._return_execution(self.shipment),
                       user=self.user_a, captures=[])
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, "PENDING")

    def test_a_failed_return_cant_be_accepted(self):
        # A finding on the return is a defective (lot_tally); C=0 rejects on one.
        from Tracker.models import QualityErrorsList
        from Tracker.services.qms.quality_report import upsert_defect_rows
        from Tracker.services.qms.receiving_inspection import evaluate_lot_acceptance
        et = QualityErrorsList.objects.create(tenant=self.tenant_a, error_name="Soft spot")
        upsert_defect_rows(self.report, [{"error_type_id": et.id, "severity": "MAJOR"}])
        evaluate_lot_acceptance(self.report)
        self.assertEqual(self.report.status, "FAIL")
        with self.assertRaisesRegex(ValueError, "failed its sampling plan"):
            self.osp.accept_return(self.report, self.user_a)


# --- D4: timer / computed captures ---------------------------------------------------------

class TimerCaptureStoredUnwrappedTests(_Dwi):
    T_NODE = "77777777-7777-7777-7777-777777777777"

    def _timer_substep(self):
        return Substep.objects.create(
            tenant=self.tenant, step=self.step, order=0, title="Soak",
            body_blocks={"type": "doc", "content": [
                {"type": "timer", "attrs": {"node_id": self.T_NODE, "required": False}}]})

    def test_a_timer_resumes_as_captured(self):
        from Tracker.services.dwi.operator_capture import build_capture_state
        sub = self._timer_substep()
        self._submit(sub, [{"node_id": self.T_NODE, "kind": "timer",
                            "value_json": {"elapsed_seconds": 30}}])
        state = build_capture_state(self.step_execution)
        self.assertEqual(state[str(sub.id)][self.T_NODE], {"elapsed_seconds": 30})

    def test_an_old_wrapped_row_reads_too(self):
        from Tracker.services.dwi.operator_capture import _response_from_stored
        sr = SubstepResponse(kind="timer", value_json={"value_json": {"elapsed_seconds": 9}})
        self.assertEqual(_response_from_stored("timer", {}, sr), {"elapsed_seconds": 9})


# --- D5: a pre-signed block names its signer -------------------------------------------------

class PreSignedBlockNamesItsSignerTests(_Dwi):
    A_NODE = "99999999-9999-9999-9999-999999999999"

    def test_a_handover_names_who_signed(self):
        from Tracker.models import PersonnelRole, QualityReportPersonnel, User
        from Tracker.services.dwi.gate_signature import sign_gate
        sub = Substep.objects.create(
            tenant=self.tenant, step=self.step, order=0, title="Final check",
            is_inspection_point=True, body_blocks={"type": "doc", "content": [
                {"type": "attestationCheckpoint", "attrs": {
                    "node_id": self.A_NODE, "kind": "signature", "label": "Checked by"}}]})
        self.user.set_password("a-pw")
        self.user.save()
        sign_gate(substep=sub, node_id=self.A_NODE, user=self.user, signature_data="data:x",
                  password="a-pw", step_execution=self.step_execution)
        b = User.objects.create_user(username="b-op", email="b@x.test", password="x",
                                     tenant=self.tenant)
        self._submit(sub, [{"node_id": self.A_NODE, "kind": "attestation",
                            "signature": {"data_uri": "data:x"}}], user=b)
        sig = SubstepResponse.objects.get(step_execution=self.step_execution, substep=sub,
                                          node_id=self.A_NODE).value_json["signature"]
        self.assertEqual(sig["user_id"], self.user.pk)
        report = self._report(sub)
        self.assertEqual(list(QualityReportPersonnel.objects.filter(
            quality_report=report, role=PersonnelRole.WITNESS).values_list("user_id", flat=True)),
            [self.user.pk])
        completion = SubstepCompletion.objects.get(step_execution=self.step_execution, substep=sub)
        self.assertEqual(completion.completed_by_id, b.pk)   # the submitter is still recorded


# --- F3: corrected isn't found (user ruling 2026-12-09) -------------------------------------

class CorrectedDefectsAreNotFindingsTests(_Dwi):

    def _rework(self, purpose):
        return Substep.objects.create(
            tenant=self.tenant, step=self.step, order=0, title="Repair and inspect the rework",
            is_inspection_point=True, body_blocks={"type": "doc", "content": [
                {"type": "errorTypesField", "attrs": {"node_id": self.d_node, "purpose": purpose}},
                {"type": "qualityStatusField", "attrs": {"node_id": self.s_node}}]})

    def _rework_capture(self, purpose):
        from Tracker.models import QualityErrorsList
        et = QualityErrorsList.objects.create(tenant=self.tenant, error_name="Spray angle drift")
        sub = self._rework(purpose)
        self._submit(sub, [{"node_id": self.d_node, "kind": "defects",
                            "rows": [{"error_type_id": str(et.id), "severity": "MAJOR"}]},
                           self._status("PASS")])
        return self._report(sub)

    def test_a_major_correction_with_a_pass_passes_and_counts_once(self):
        from Tracker.models import QualityReportDefect, QuarantineDisposition
        report = self._rework_capture("corrected")
        self.assertEqual(report.status, "PASS")
        self.assertIsNone(report.ncr_id)
        self.assertFalse(QuarantineDisposition.objects.filter(quality_reports=report).exists())
        # Recorded as a correction, not a new defect: the Pareto reads findings.
        self.assertEqual(QualityReportDefect.objects.filter(report=report).findings().count(), 0)
        self.assertEqual(QualityReportDefect.objects.filter(report=report).corrections().count(), 1)

    def test_a_major_finding_with_a_pass_still_fails(self):                 # should stay
        self.assertEqual(self._rework_capture("found").status, "FAIL")


# --- P1–P5 ----------------------------------------------------------------------------------

class StripCredentialsDropsTheSlotTests(SimpleTestCase):                  # P1

    def test_a_signature_that_held_a_password_is_unsigned(self):
        from Tracker.services.dwi.operator_capture import strip_credentials
        draft = {"n": {"detected": {"data_uri": "x", "password": "p"},
                       "verified": {"cosign_email": "q@x.test", "cosign_password": "p"},
                       "note": "kept"}}
        self.assertEqual(strip_credentials(draft), {"n": {"note": "kept"}})


class ReplayComparesWhatWasSentTests(_Dwi):                               # P2
    SIG_NODE = "88888888-8888-8888-8888-888888888888"

    def test_an_unchanged_signed_substep_is_a_replay(self):
        from Tracker.services.dwi.operator_capture import _committed_replay
        sub = Substep.objects.create(
            tenant=self.tenant, step=self.step, order=0, title="Sign",
            body_blocks={"type": "doc", "content": [
                {"type": "inspectionSignatures", "attrs": {"node_id": self.SIG_NODE}}]})
        caps = [{"node_id": self.SIG_NODE, "kind": "signatures",
                 "detected": {"user_id": self.user.pk}}]
        self._submit(sub, caps)
        self.assertIsNotNone(_committed_replay(sub, self.step_execution, None, caps, None))


class FinishedVisitTakesOnlyACorrectionTests(_Dwi):                       # P3

    def test_new_work_on_a_finished_visit_is_refused(self):
        sub = self._substep()
        StepExecution.objects.filter(pk=self.step_execution.pk).update(status="COMPLETED")
        self.step_execution.refresh_from_db()
        with self.assertRaisesRegex(ValidationError, "has finished this step"):
            self._submit(sub, [self._reading(0.5)])


class VoidSupersedesARecordedPendingTests(_Dwi):                          # P4

    def test_an_explicit_pending_is_superseded(self):
        from Tracker.services.qms.report_supersede import void_completion
        sub = self._substep()
        result = self._submit(sub, [self._status("PENDING")])
        report = self._report(sub)
        void_completion(SubstepCompletion.objects.get(pk=result.completion_id), self.user, "wrong")
        report.refresh_from_db()
        self.assertIsNotNone(report.superseded_at)


class ArchivedReportIsNotThePairsTests(_Dwi):                             # P5

    def test_a_capture_after_an_archive_gets_a_new_report(self):
        from Tracker.services.dwi.operator_capture import ensure_quality_report
        sub = self._substep()
        bound = ensure_quality_report(sub, self.step_execution, self.user)
        QualityReports.objects.filter(pk=bound.pk).update(archived=True)
        try:
            self._submit(sub, [self._reading(0.5)])
        except IntegrityError as e:   # pragma: no cover — the failure this test proves
            self.fail(f"capture after an archive hit the pair constraint: {e}")
        live = QualityReports.objects.get(substep=sub, step_execution=self.step_execution,
                                          archived=False)
        self.assertNotEqual(live.pk, bound.pk)
