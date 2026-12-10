"""DWI hunt, 2026-12-09 (batch 22). Each test failed on the code before its fix.

Rulings: credentials never stored (D1); a report's status is the worst of the
explicit verdict, the readings and the findings (V1–V4, P1); an unchanged replay of a
committed substep is a no-op (R1–R6). O1–O3 the rest.
"""
import ast
import json
import os
from decimal import Decimal
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import SimpleTestCase

from Tracker.models import (
    MeasurementDefinition, QualityReports, StepExecution, Substep, SubstepCompletion,
    SubstepResponse,
)
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_dwi import DwiPhase1BaseTestCase
from Tracker.tests.test_outside_process import _OSPFixtureMixin
from Tracker.utils.tenant_context import set_current_tenant_id


class _Dwi(DwiPhase1BaseTestCase):

    def setUp(self):
        set_current_tenant_id(self.tenant.id)
        self.md = MeasurementDefinition.objects.create(
            tenant=self.tenant, label="OD", type="NUMERIC", unit="in",
            nominal=0.5, upper_tol=0.01, lower_tol=0.01, step=self.step)
        self.m_node = "11111111-1111-1111-1111-111111111111"
        self.s_node = "33333333-3333-3333-3333-333333333333"
        self.d_node = "55555555-5555-5555-5555-555555555555"

    def _substep(self, *, status=True, defects=False, title="Measure OD"):
        content = [{"type": "measurementInput", "attrs": {
            "node_id": self.m_node, "required": False,
            "measurement_definition_id": str(self.md.id)}}]
        if defects:
            content.append({"type": "errorTypesField", "attrs": {"node_id": self.d_node}})
        if status:
            content.append({"type": "qualityStatusField", "attrs": {"node_id": self.s_node}})
        return Substep.objects.create(tenant=self.tenant, step=self.step, order=0, title=title,
                                      is_inspection_point=True,
                                      body_blocks={"type": "doc", "content": content})

    def _reading(self, value, **kw):
        return {"node_id": self.m_node, "kind": "measurement",
                "measurement_definition_id": str(self.md.id), "value_numeric": value, **kw}

    def _status(self, verdict):
        return {"node_id": self.s_node, "kind": "status", "status": verdict}

    def _submit(self, substep, captures, user=None):
        from Tracker.services.dwi.operator_capture import submit_substep
        return submit_substep(substep=substep, step_execution=self.step_execution,
                              user=user or self.user, captures=captures)

    def _report(self, substep):
        return QualityReports.objects.get(substep=substep, step_execution=self.step_execution)


# --- D1 ------------------------------------------------------------------------------------

class CredentialsNeverStoredTests(_Dwi):

    SECRET = "s3cret-Pa55"

    def test_a_draft_save_stores_no_password_and_logs_none(self):
        from auditlog.models import LogEntry
        from Tracker.services.dwi.operator_capture import save_capture_draft
        sub = self._substep()
        save_capture_draft(self.step_execution, sub, {self.s_node: {
            "detected": {"data_uri": "x", "password": self.SECRET},
            "verified": {"cosign_email": "qa@x.test", "cosign_password": self.SECRET}}})
        self.step_execution.refresh_from_db()
        self.assertNotIn(self.SECRET, json.dumps(self.step_execution.capture_draft))
        self.assertNotIn("qa@x.test", json.dumps(self.step_execution.capture_draft))
        for entry in LogEntry.objects.all():
            self.assertNotIn(self.SECRET, json.dumps(entry.changes, default=str))

    def test_the_scrub_command_removes_old_ones(self):
        from auditlog.models import LogEntry
        from django.contrib.contenttypes.models import ContentType
        leaky = {str(self.step.id): {"n": {"verified": {"cosign_password": self.SECRET}}}}
        StepExecution.objects.filter(pk=self.step_execution.pk).update(capture_draft=leaky)
        entry = LogEntry.objects.create(
            content_type=ContentType.objects.get_for_model(StepExecution),
            object_pk=str(self.step_execution.pk), object_repr="x", action=1,
            changes={"capture_draft": ["{}", json.dumps(leaky)]})
        out = StringIO()
        call_command("scrub_draft_credentials", "--dry-run", stdout=out)
        self.assertNotIn(self.SECRET, out.getvalue())
        self.assertIn("would be scrubbed: 1", out.getvalue())
        self.step_execution.refresh_from_db()
        self.assertIn(self.SECRET, json.dumps(self.step_execution.capture_draft))   # dry run
        call_command("scrub_draft_credentials", stdout=StringIO())
        self.step_execution.refresh_from_db()
        entry.refresh_from_db()
        self.assertNotIn(self.SECRET, json.dumps(self.step_execution.capture_draft))
        self.assertNotIn(self.SECRET, json.dumps(entry.changes))


# --- V1–V4: the worst verdict -------------------------------------------------------------

class WorstVerdictTests(_Dwi):

    def test_the_inspectors_fail_stands_beside_in_spec_readings(self):      # V1
        sub = self._substep()
        self._submit(sub, [self._reading(0.5), self._status("FAIL")])
        self.assertEqual(self._report(sub).status, "FAIL")

    def test_the_inspectors_pass_doesnt_hide_an_out_of_spec_reading(self):
        sub = self._substep()
        self._submit(sub, [self._reading(0.6), self._status("PASS")])
        self.assertEqual(self._report(sub).status, "FAIL")

    def test_an_explicit_pending_waits(self):                                # V2
        sub = self._substep()
        self._submit(sub, [self._reading(0.5), self._status("PENDING")])
        self.assertEqual(self._report(sub).status, "PENDING")

    def test_a_fail_entered_first_isnt_recomputed_to_pass(self):             # V3
        sub = self._substep()
        self._submit(sub, [self._status("FAIL"), self._reading(0.5)])
        self.assertEqual(self._report(sub).status, "FAIL")

    def test_a_major_defect_after_an_in_spec_reading_fails(self):            # V4
        from Tracker.models import QualityErrorsList
        err = QualityErrorsList.objects.create(tenant=self.tenant, error_name="Crack", error_example="x")
        sub = self._substep(status=False, defects=True)
        self._submit(sub, [self._reading(0.5), {"node_id": self.d_node, "kind": "defects", "rows": [
            {"error_type_id": str(err.id), "severity": "MAJOR"}]}])
        report = self._report(sub)
        self.assertEqual(report.status, "FAIL")
        self.assertIsNotNone(report.ncr_id)


class DefectSeverityVerdictTests(_Dwi):
    """User ruling 2026-12-09: an explicit PASS is overridden only by a MAJOR/CRITICAL
    defect or an out-of-spec reading; with no verdict any finding fails it."""

    def setUp(self):
        super().setUp()
        from Tracker.models import QualityErrorsList
        self.err = QualityErrorsList.objects.create(tenant=self.tenant, error_name="Burr",
                                                    error_example="x")

    def _with(self, severity, verdict=None, reading=0.5):
        sub = self._substep(status=verdict is not None, defects=True)
        caps = [self._reading(reading), {"node_id": self.d_node, "kind": "defects", "rows": [
            {"error_type_id": str(self.err.id), "severity": severity}]}]
        if verdict is not None:
            caps.append(self._status(verdict))
        self._submit(sub, caps)
        return self._report(sub).status

    def test_explicit_pass_with_a_minor_defect_passes(self):
        self.assertEqual(self._with("MINOR", "PASS"), "PASS")

    def test_explicit_pass_with_a_major_defect_fails(self):
        self.assertEqual(self._with("MAJOR", "PASS"), "FAIL")

    def test_no_verdict_with_a_minor_defect_fails(self):
        self.assertEqual(self._with("MINOR"), "FAIL")

    def test_explicit_pass_with_an_out_of_spec_reading_fails(self):
        self.assertEqual(self._with("MINOR", "PASS", reading=0.6), "FAIL")


class OspRejectFailsTests(_OSPFixtureMixin, TenantTestCase):                 # P1

    def test_a_rejected_return_is_fail_after_the_rollup_passed_it(self):
        from Tracker.services.dwi.operator_capture import submit_substep
        from Tracker.services.mes import outside_process as osp
        self._build_fixtures(n_parts=2)
        sub = Substep.objects.create(tenant=self.tenant_a, step=self.osp_step, order=0,
                                     title="Verify hardness", is_inspection_point=True)
        shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        report = osp.receive_parts_back(shipment, self.user_a)
        submit_substep(substep=sub, step_execution=osp._return_execution(shipment),
                       user=self.user_a, captures=[])
        # The plan decides a return now (DWI hunt round 2, D3), so an empty submit leaves
        # it PENDING; set the PASS a rollup used to give, to test the reject over it.
        QualityReports.objects.filter(pk=report.pk).update(status="PASS")
        report.refresh_from_db()
        osp.reject_return(report, self.user_a)
        report.refresh_from_db()
        self.assertEqual(report.status, "FAIL")


# --- R1–R6: replays -----------------------------------------------------------------------

class ReplayTests(_Dwi):

    def test_a_replay_isnt_re_judged_by_todays_gauge(self):                  # R1
        from Tracker.models import Equipments, EquipmentStatus, EquipmentType
        et = EquipmentType.objects.create(tenant=self.tenant, name="Mic")
        gauge = Equipments.objects.create(tenant=self.tenant, name="MIC-9", serial_number="MIC-9",
                                          equipment_type=et)
        sub = self._substep()
        caps = [self._reading(0.5, equipment_id=str(gauge.id)), self._status("PASS")]
        self._submit(sub, caps)
        Equipments.objects.filter(pk=gauge.pk).update(status=EquipmentStatus.OUT_OF_SERVICE)
        self._submit(sub, caps)   # replay: no refusal

    def test_a_replay_keeps_the_worker_credited(self):                       # R2
        from django.contrib.auth import get_user_model
        other = get_user_model().objects.create_user(
            username="dwi-other", email="o@dwi.test", password="x", tenant=self.tenant)
        sub = self._substep()
        caps = [self._reading(0.5), self._status("PASS")]
        self._submit(sub, caps)
        self._submit(sub, caps, user=other)
        completion = SubstepCompletion.objects.get(substep=sub, step_execution=self.step_execution,
                                                   is_voided=False)
        self.assertEqual(completion.completed_by_id, self.user.pk)
        sr = SubstepResponse.objects.get(substep=sub, step_execution=self.step_execution,
                                         node_id=self.s_node)
        self.assertEqual(sr.responded_by_id, self.user.pk)

    def test_a_five_decimal_reading_matches_itself(self):                    # R3
        sub = self._substep()
        caps = [self._reading(0.50001), self._status("PASS")]
        self._submit(sub, caps)
        self._submit(sub, caps)

    def test_a_handovers_complete_carries_the_finders_signature(self):       # R4
        from django.contrib.auth import get_user_model
        from Tracker.services.dwi import operator_capture as oc
        finder = self.user
        other = get_user_model().objects.create_user(
            username="dwi-next", email="n@dwi.test", password="x", tenant=self.tenant)
        sub = Substep.objects.create(tenant=self.tenant, step=self.step, order=1, title="Sign",
                                     body_blocks={"type": "doc", "content": [
                                         {"type": "inspectionSignatures", "attrs": {
                                             "node_id": "sig", "detected_assurance": "signature"}}]})
        stored = {"user_id": finder.pk, "data_uri": "data:image/png;base64,AAAA"}
        cap = {"node_id": "sig", "kind": "signatures", "detected": {"user_id": finder.pk}}
        out = oc._check_detected_assurance(cap, user=other, substep=sub, stored=stored)
        self.assertEqual(out["detected"], stored)

    def _voided_capture(self, sub, node_id, value_json):
        SubstepResponse.objects.create(tenant=self.tenant, step_execution=self.step_execution,
                                       substep=sub, node_id=node_id, kind="COMPONENT_INSTALL",
                                       value_json=value_json, responded_by=self.user)
        SubstepCompletion.objects.create(tenant=self.tenant, substep=sub,
                                         step_execution=self.step_execution,
                                         completed_by=self.user, is_voided=True)

    def test_a_voided_capture_isnt_a_replay_target(self):                    # R5
        from Tracker.services.dwi.operator_capture import _replayed_rows
        sub = self._substep(status=False, title="Install")
        self._voided_capture(sub, "rows", {"rows": [{"slot": "A", "part": "old"}]})
        self.assertFalse(_replayed_rows(sub, self.step_execution, "rows",
                                        {"rows": [{"slot": "A", "part": "new"}]}))

    def test_a_voided_captures_signature_isnt_carried(self):                 # R6
        from Tracker.services.dwi.operator_capture import _stamp_signers
        sub = self._substep(status=False, title="Witness")
        self._voided_capture(sub, "att", {"signature": {"user_id": self.user.pk,
                                                        "signed_at": "2020-01-01T00:00:00",
                                                        "data_uri": "old"}})
        out = _stamp_signers({"node_id": "att", "kind": "attestation",
                              "signature": {"user_id": self.user.pk, "data_uri": "new"}},
                             user=self.user, substep=sub, step_execution=self.step_execution,
                             batch_execution=None)
        self.assertNotEqual(out["signature"].get("signed_at"), "2020-01-01T00:00:00")


# --- O1–O3 --------------------------------------------------------------------------------

class OneWayToOpenAVisitTests(SimpleTestCase):

    def test_no_bare_visit_create(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        found, scanned = [], 0
        for top in ("services", "viewsets", "serializers", "models"):
            for dirpath, _, files in os.walk(os.path.join(root, top)):
                if '__pycache__' in dirpath:
                    continue
                for fn in files:
                    if not fn.endswith('.py'):
                        continue
                    path = os.path.join(dirpath, fn)
                    src = open(path, encoding='utf-8').read()
                    lines = src.splitlines()
                    scanned += 1
                    for node in ast.walk(ast.parse(src)):
                        if not isinstance(node, ast.Call):
                            continue
                        f = node.func
                        bare = ((isinstance(f, ast.Attribute) and f.attr == "create"
                                 and isinstance(f.value, ast.Attribute)
                                 and isinstance(f.value.value, ast.Name)
                                 and f.value.value.id == "StepExecution")
                                or (isinstance(f, ast.Name) and f.id == "StepExecution"))
                        if not bare:
                            continue
                        near = " ".join(lines[max(0, node.lineno - 2):node.lineno])
                        if "open-visit-ok" in near:
                            continue
                        found.append(f"{os.path.relpath(path, root)}:{node.lineno}")
        self.assertGreater(scanned, 50, "the lint scanned almost nothing — check the walk")
        self.assertFalse(found, "Open a visit with services/mes/parts.open_visit (it makes the "
                                "substep sampling decisions):\n  " + "\n  ".join(found))


class LoadVisitsAreSampledTests(_Dwi):

    def test_a_first_step_loads_visit_has_sampling_decisions(self):        # O1
        from Tracker.models import Parts, PartsStatus, SamplingDecision
        from Tracker.services.dwi.batch_lifecycle import start_load
        Substep.objects.create(tenant=self.tenant, step=self.step, order=0, title="Look")
        p = Parts.objects.create(tenant=self.tenant, ERP_id="SPC-LOAD-1", part_type=self.part_type,
                                 work_order=self.work_order, step=self.step,
                                 part_status=PartsStatus.PENDING)
        start_load(work_order=self.work_order, step=self.step, parts=[p], user=self.user)
        visit = StepExecution.objects.get(part=p, step=self.step)
        self.assertTrue(SamplingDecision.objects.filter(step_execution=visit).exists())


class EmptyOptionalReadingTests(_Dwi):

    def test_an_empty_optional_reading_with_a_gauge_is_skipped(self):      # O2
        from Tracker.models import Equipments, EquipmentType
        et = EquipmentType.objects.create(tenant=self.tenant, name="Mic2")
        gauge = Equipments.objects.create(tenant=self.tenant, name="MIC-8", serial_number="MIC-8",
                                          equipment_type=et)
        sub = self._substep()
        self._submit(sub, [self._reading(None, equipment_id=str(gauge.id)), self._status("PASS")])
        self.assertEqual(self._report(sub).status, "PASS")
