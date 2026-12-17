"""Change-control hunt round 3 — 2026-12-10 (batch 32). Each test failed on the code
before its fix."""
from django.utils import timezone

from Tracker.models import CAPA, CapaTasks
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_capa_plan_gate import CapaPlanApproverTests
from Tracker.tests.test_change_control import PcrRebaseTestCase, RegulatedModeEndToEndTestCase


# --- 1: a CAPA needing approval is held until approved, whatever its status ----------------

class WithdrawnPlanApprovalTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.capa = CAPA.objects.create(
            capa_type='CORRECTIVE', severity='MAJOR', problem_statement="Bores oversize",
            initiated_by=self.user_a, assigned_to=self.user_a)
        CAPA.objects.filter(pk=self.capa.pk).update(  # tenant-safe: fixture, by pk
            approval_required=True, approval_status='PENDING')
        self.capa.refresh_from_db()

    def test_withdrawing_the_request_doesnt_open_the_plan(self):
        from Tracker.services.core.approval import _revert_capa
        from Tracker.services.qms.capa import capa_plan_refusal, complete_capa_task
        _revert_capa(self.capa, None)   # what withdrawing the pending request does
        self.capa.refresh_from_db()
        self.assertEqual((self.capa.approval_required, self.capa.approval_status),
                         (True, 'NOT_REQUIRED'))
        self.assertIn("needs plan approval; request it", capa_plan_refusal(self.capa) or "")
        task = CapaTasks.objects.create(capa=self.capa, task_type='CORRECTIVE',
                                        description="Re-tool", assigned_to=self.user_a)
        with self.assertRaisesMessage(ValueError, "request it"):
            complete_capa_task(task, self.user_a, notes="done")


# --- 2: delegation is a plain hand-off ------------------------------------------------------

class DelegationTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.models import TenantGroup, User, UserRole
        mk = lambda n: User.objects.create_user(username=n, email=f"{n}@x.test", password="pw",
                                                tenant=self.tenant_a)
        self.requester, self.alice, self.bob, self.carol = mk("req"), mk("alice"), mk("bob"), mk("carol")
        self.qa = TenantGroup.objects.create(tenant=self.tenant_a, name="T-QA", is_custom=True)
        for u in (self.alice, self.carol):
            UserRole.objects.create(user=u, group=self.qa)
        for u in (self.alice, self.bob, self.carol):
            self.grant_tenant_permissions(u, self.tenant_a, [
                'respond_to_approval', 'view_approvalrequest', 'view_approvalresponse',
                'full_tenant_access'])

    def _request(self, **kw):
        from Tracker.models import ApprovalRequest, GroupApproverAssignment
        fields = dict(tenant=self.tenant_a, approval_type='ECO', requested_by=self.requester,
                      delegation_policy='OPTIONAL', flow_type='ALL_REQUIRED',
                      approval_number=ApprovalRequest.generate_approval_number(tenant=self.tenant_a))
        fields.update(kw)
        req = ApprovalRequest.objects.create(**fields)
        GroupApproverAssignment.objects.create(approval_request=req, group=self.qa,
                                               sequence_order=0 if kw.get('sequence_type') == 'SEQUENTIAL' else None)
        return req

    def _delegate(self, req, by, to, reason="On leave this week"):
        from Tracker.services.core.approval import submit_approval_response
        return submit_approval_response(req, by, 'DELEGATED', comments=reason, delegate_to=to)

    def test_a_hand_off_approves_nothing(self):
        req = self._request()
        self._delegate(req, self.alice, self.bob)
        req.refresh_from_db()
        self.assertEqual(req.status, 'PENDING')

    def test_the_delegate_takes_the_group_seat_at_its_stage(self):
        from Tracker.services.core.approval import submit_approval_response
        from Tracker.services.core.approval_stages import pending_users
        req = self._request(sequence_type='SEQUENTIAL')
        self._delegate(req, self.alice, self.bob)
        # Only the delegate is waited on: the seat covers the group, not a second one.
        self.assertEqual([u.pk for u in pending_users(req)], [self.bob.pk])
        submit_approval_response(req, self.bob, 'APPROVED', comments="ok")
        req.refresh_from_db()
        self.assertEqual(req.status, 'APPROVED')

    def test_delegation_needs_a_reason_and_an_eligible_delegate(self):
        from django.core.exceptions import ValidationError
        req = self._request()
        with self.assertRaisesMessage(ValidationError, "Say why"):
            self._delegate(req, self.alice, self.bob, reason="")
        with self.assertRaisesMessage(ValidationError, "asked for this approval"):
            self._delegate(req, self.alice, self.requester)

    def test_the_endpoint_takes_the_same_guards(self):
        from Tracker.models import ApprovalResponse, ApproverAssignment
        req = self._request()
        # Carol named too, so Alice's answer leaves it open.
        ApproverAssignment.objects.create(approval_request=req, user=self.carol, is_required=True)
        resp = ApprovalResponse.objects.create(approval_request=req, approver=self.alice,
                                               decision='APPROVED', comments="yes")
        self.authenticate_as(self.alice, self.tenant_a)
        out = self.client.post(f"/api/ApprovalResponses/{resp.id}/delegate/",
                               {"delegatee_id": self.bob.id, "reason": "away"}, format="json")
        self.assertEqual(out.status_code, 400, out.content)
        self.assertIn("already responded", out.content.decode())

    def test_a_raw_withdrawn_decision_is_refused(self):
        req = self._request()
        self.authenticate_as(self.alice, self.tenant_a)
        out = self.client.post(f"/api/ApprovalRequests/{req.id}/submit-response/",
                               {"decision": "WITHDRAWN"}, format="json")
        self.assertEqual(out.status_code, 400, out.content)
        req.refresh_from_db()
        self.assertEqual(req.status, 'PENDING')


# --- 3: cancelling a change ends the whole change -------------------------------------------

class CancelTheWholeChangeTests(PcrRebaseTestCase):

    def test_cancelling_an_order_cancels_its_request_with_the_reason(self):
        from Tracker.models import ApprovalRequest
        from Tracker.services.change_control.process_change import cancel_pco
        pcr_b, pco_b = self._approved_then_brought_up()
        self.assertEqual(pcr_b.status, 'SUBMITTED')
        cancel_pco(pco_b, user=self.user_a, reason="Customer withdrew the request")
        pcr_b.refresh_from_db()
        pco_b.refresh_from_db()
        self.assertEqual((pcr_b.status, pco_b.status), ('CANCELLED', 'CANCELLED'))
        self.assertIn("Customer withdrew", pcr_b.rejected_reason)
        self.assertEqual(pco_b.cancel_reason, "Customer withdrew the request")
        self.assertFalse(ApprovalRequest.objects.filter(
            object_id__in=[str(pcr_b.pk), str(pco_b.pk)], status='PENDING').exists())


# --- 4: the requester isn't a required approver where they can't decide it ------------------

class RequesterNotAssignedRegulatedTests(RegulatedModeEndToEndTestCase):

    def test_a_qa_manager_submitting_keeps_a_seat_they_can_sign(self):
        # Since the two-person rule on the request (user ruling 2026-12-17) the author may
        # sign a REGULATED change, so a named author keeps their seat — and can fill it:
        # the deadlock this guarded (a seat that could never answer) can't happen.
        from Tracker.models import ApprovalTemplate, ApprovalResponse
        tpl = ApprovalTemplate.objects.get(tenant=self.tenant_a, approval_type='PCR_APPROVAL')
        tpl.default_approvers.set([self.user_a, self.approver_1, self.approver_2])
        pcr, ar = self._submitted_pcr()
        for who in (self.approver_1, self.approver_2):
            ApprovalResponse.submit_response(approval_request=ar, approver=who,
                                             decision='APPROVED', comments='ok')
        ApprovalResponse.submit_response(approval_request=ar, approver=self.user_a,
                                         decision='APPROVED', comments='Author, signing as QA')
        ar.refresh_from_db()
        self.assertEqual(ar.status, 'APPROVED')


class RequesterNotAssignedCapaTests(CapaPlanApproverTests):

    def test_two_qa_managers_the_other_one_decides(self):
        from Tracker.models import ApprovalTemplate, User, UserRole
        from Tracker.services.core.approval import submit_approval_response
        ApprovalTemplate.objects.filter(approval_type="CAPA_MAJOR").update(
            approval_flow_type="ALL_REQUIRED")
        ApprovalTemplate.objects.get(approval_type="CAPA_MAJOR").default_groups.clear()
        dana = User.objects.create_user(username='dana', password='pw', tenant=self.tenant_a)
        UserRole.objects.create(user=dana, group=self.qa_group)
        capa = CAPA.objects.create(capa_type='CORRECTIVE', severity='MAJOR', problem_statement="Burr",
                                   initiated_by=self.maria, assigned_to=self.maria)
        req = self._request(capa)
        submit_approval_response(req, dana, 'APPROVED')
        capa.refresh_from_db()
        self.assertEqual(capa.approval_status, 'APPROVED')


# --- 5: the diff covers everything the editor can change ------------------------------------

class DiffCoversTheRoutingTests(TenantTestCase):

    def test_every_routing_field_is_diffed_or_left_out_on_purpose(self):
        from Tracker.models import ProcessStep, Processes, StepEdge, Steps
        from Tracker.services.change_control import diff as d
        covered = {
            Processes: set(d._PROCESS_DIFF_FIELDS),
            Steps: set(d._STEP_DIFF_FIELDS) | set(d._STEP_DIFF_M2M),
            ProcessStep: set(d._PROCESS_STEP_DIFF_FIELDS),
            StepEdge: set(d._EDGE_DIFF_FIELDS),
        }
        for model, diffed in covered.items():
            fields = ({f.attname for f in model._meta.concrete_fields}
                      | {m.name for m in model._meta.many_to_many})
            left_out = d._NOT_ROUTING[model.__name__]
            with self.subTest(model=model.__name__):
                self.assertEqual(fields - diffed - left_out, set(),
                                 "a new field: diff it, or say it's not part of the routing")
                self.assertEqual((diffed | left_out) - fields, set(), "listed but not a field")


class TerminalStatusWithdrawsApprovalsTests(RegulatedModeEndToEndTestCase):

    def test_changing_a_drafts_terminal_status_withdraws_the_approvals(self):
        from Tracker.models import ApprovalResponse, ProcessStep
        from Tracker.services.change_control.draft_refresh import refresh_submitted_change
        from Tracker.services.mes.steps import create_new_step_version
        pcr, ar = self._submitted_pcr()
        ApprovalResponse.submit_response(approval_request=ar, approver=self.approver_1,
                                         decision='APPROVED', comments='ok')
        pcr.refresh_from_db()
        draft = pcr.draft_process_version
        done = ProcessStep.objects.get(process=draft, step__is_terminal=True).step
        create_new_step_version(done, user=self.user_a, change_description='Ship it',
                                process=draft, terminal_status='SHIPPED')
        self.assertEqual(refresh_submitted_change(draft.pk, user=self.user_a), 1)


# --- 7: only the current revision of a document is released ---------------------------------

class ReleaseTheCurrentRevisionTests(TenantTestCase):

    def test_a_revised_document_cant_release_its_old_revision(self):
        from django.core.files.base import ContentFile
        from Tracker.models import Documents
        from Tracker.services.core.documents import release_document

        def doc(version, status, current, previous=None):
            d = Documents(tenant=self.tenant_a, file_name="SOP-1.pdf", status=status,
                          version=version, is_current_version=current, previous_version=previous)
            d.file.save(f"sop-v{version}.pdf", ContentFile(b"%PDF-1.4"), save=False)
            d.save()
            return d
        v1 = doc(1, "APPROVED", False)
        doc(2, "DRAFT", True, previous=v1)
        with self.assertRaisesMessage(ValueError, "has been revised"):
            release_document(v1, self.user_a)
        v1.refresh_from_db()
        self.assertEqual(v1.status, "APPROVED")


# --- 8: one extension at a time, and only ever later --------------------------------------

from Tracker.tests.test_temporary_change import TemporaryChangeTests  # noqa: E402


class ExtensionTests(TemporaryChangeTests):

    def test_a_second_extension_waits_for_the_first(self):
        from datetime import timedelta
        from Tracker.services.change_control.process_change import propose_temporary_extension
        pcr = self._temporary_pcr()
        self._implement(pcr)
        propose_temporary_extension(pcr, user=self.user_a,
                                    temporary_until=self.today + timedelta(days=60),
                                    justification="Late fixture")
        with self.assertRaisesMessage(ValueError, "already extends"):
            propose_temporary_extension(pcr, user=self.user_a,
                                        temporary_until=self.today + timedelta(days=90),
                                        justification="Later still")

    def test_an_extension_never_pulls_the_date_back(self):
        from datetime import timedelta
        from Tracker.models import ProcessChangeMigrationDisposition, Processes
        from Tracker.services.change_control import approve_pcr, implement_pco, submit_pcr
        from Tracker.services.change_control.process_change import (
            ChangeControlMode, propose_temporary_extension)
        pcr = self._temporary_pcr()
        pco = self._implement(pcr)
        ext = propose_temporary_extension(pcr, user=self.user_a,
                                          temporary_until=self.today + timedelta(days=60),
                                          justification="Late fixture")
        submit_pcr(ext, user=self.user_a)
        ext_pco = approve_pcr(ext, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        # Moved later meanwhile (another extension, or by hand).
        later = self.today + timedelta(days=90)
        Processes.objects.filter(pk=pco.draft_process_version_id).update(temporary_until=later)
        with self.assertRaisesMessage(ValueError, "not after"):
            implement_pco(ext_pco, user=self.user_a,
                          migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
                          mode=ChangeControlMode.SIMPLIFIED)
        self.assertEqual(Processes.objects.get(pk=pco.draft_process_version_id).temporary_until, later)


# --- 9: a PCR's draft isn't submitted for approval on its own ---------------------------------

class PcrDraftSubmissionTests(PcrRebaseTestCase):

    def test_a_change_requests_draft_isnt_submitted_by_itself(self):
        from Tracker.models import ApprovalTemplate
        from Tracker.services.mes.processes import submit_process_for_approval
        ApprovalTemplate.objects.get_or_create(
            tenant=self.tenant_a, approval_type='PROCESS_APPROVAL',
            defaults={'template_name': 'Process Approval'})
        pcr, draft = self._propose(title='Sneak')
        with self.assertRaisesMessage(ValueError, "belongs to a process change request"):
            submit_process_for_approval(draft, self.user_a)


# --- 6: a version's history is the line that was in force, never a branch ------------------

class BranchedHistoryTests(PcrRebaseTestCase):

    def _v2_after_an_abandoned_draft(self):
        from Tracker.models import Processes
        from Tracker.services.change_control.process_change import cancel_pcr
        pcr_a, _draft_a = self._propose(title='Abandoned')       # forked FIRST
        cancel_pcr(pcr_a, user=self.user_a, reason="Dropped")
        pcr_b, draft_b = self._propose(title='Shipped')
        self._edit_step_on_draft(draft_b, self.cleaning.identity_id, description='B')
        self._approve_and_implement(pcr_b)
        return Processes.objects.get(pk=draft_b.pk)

    def test_the_history_follows_the_line_in_force(self):
        v2 = self._v2_after_an_abandoned_draft()
        self.assertEqual([p.pk for p in v2.get_version_history()], [self.baseline.pk, v2.pk])
        self.assertEqual([p.pk for p in self.baseline.get_version_history()],
                         [self.baseline.pk, v2.pk])

    def test_a_temporary_change_on_v2_reaches_v2_work_orders(self):
        from datetime import timedelta
        from Tracker.models import ProcessChangeMigrationDisposition
        from Tracker.services.change_control import approve_pcr, implement_pco, submit_pcr
        from Tracker.services.change_control.process_change import ChangeControlMode
        from Tracker.services.core.clock import tenant_today
        from Tracker.tests.test_change_control import _make_pcr, _make_workorder
        v2 = self._v2_after_an_abandoned_draft()
        wo = _make_workorder(self.tenant_a, v2, erp='WO-V2')
        pcr = _make_pcr(self.tenant_a, self.user_a, v2, title='Deviation on v2')
        pcr.is_temporary = True
        pcr.temporary_until = tenant_today(self.tenant_a.id) + timedelta(days=14)
        pcr.save(update_fields=['is_temporary', 'temporary_until'])
        submit_pcr(pcr, user=self.user_a)
        pco = approve_pcr(pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        implement_pco(pco, user=self.user_b,
                      migration_disposition=ProcessChangeMigrationDisposition.MIGRATE_SELECTED,
                      selected_workorder_ids=[wo.id], mode=ChangeControlMode.SIMPLIFIED)
        wo.refresh_from_db()
        self.assertNotEqual(wo.process_id, v2.pk)
