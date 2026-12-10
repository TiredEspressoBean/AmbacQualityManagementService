"""Change-control hunt round 2, 2026-12-10 (batch 27) — the approval-engine items. Each
test failed on the code before its fix. K1, K2 and K8 are in test_change_control
(PcrRebaseTestCase), which has the two-change fixture they need."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError

from Tracker.models import (
    ApprovalRequest, ApproverAssignment, CAPA, GroupApproverAssignment, TenantGroup, UserRole,
)
from Tracker.tests.base import TenantTestCase

User = get_user_model()


class _Approvals(TenantTestCase):

    def _user(self, name):
        return User.objects.create_user(username=name, email=f"{name}@x.test", password="pw",
                                        tenant=self.tenant_a)

    def _group(self, name, *members):
        # A test name: each tenant is seeded with the role groups ("QA Manager" …).
        g = TenantGroup.objects.create(tenant=self.tenant_a, name=f"T-{name}", is_custom=True)
        for u in members:
            UserRole.objects.create(user=u, group=g)
        return g

    def _capa(self):
        return CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MAJOR",
                                   problem_statement="Bores oversize", initiated_by=self.user_a)

    def _request(self, obj, *, status="PENDING", approval_type="CAPA_MAJOR", groups=(), users=()):
        req = ApprovalRequest.objects.create(
            tenant=self.tenant_a, approval_number=f"APR-{ApprovalRequest.objects.count() + 1}",
            approval_type=approval_type, content_type=ContentType.objects.get_for_model(type(obj)),
            object_id=str(obj.pk), requested_by=self.user_a, status=status,
            delegation_policy="OPTIONAL")
        for g, order in groups:
            GroupApproverAssignment.objects.create(approval_request=req, group=g, sequence_order=order)
        for u, order in users:
            ApproverAssignment.objects.create(approval_request=req, user=u, sequence_order=order)
        return req


class SuspendedApproverTests(_Approvals):                                    # K3

    def test_a_suspended_member_isnt_another_eligible_approver(self):
        from Tracker.services.core.approval import other_eligible_approvers
        from Tracker.services.core.tenant_membership import suspend_membership
        mate = self._user("qa-gone")
        g = self._group("QA Manager", self.user_a, mate)
        req = self._request(self._capa(), groups=[(g, 1)])
        suspend_membership(mate, self.tenant_a)
        self.assertFalse(other_eligible_approvers(req, self.user_a).exists())


class CapaWithdrawRevertsTests(_Approvals):                                  # K4 + plausible

    def test_withdrawing_a_capa_plan_approval_lets_it_be_asked_again(self):
        from Tracker.services.core.approval import withdraw_approval_request
        capa = self._capa()
        CAPA.objects.filter(pk=capa.pk).update(approval_status="PENDING", approval_required=True)
        withdraw_approval_request(self._request(capa), self.user_a, "Wrong plan attached")
        capa.refresh_from_db()
        self.assertEqual(capa.approval_status, "NOT_REQUIRED")

    def test_a_managers_cancel_reverts_too(self):
        from Tracker.services.core.approval import cancel_approval_request
        capa = self._capa()
        CAPA.objects.filter(pk=capa.pk).update(approval_status="PENDING", approval_required=True)
        cancel_approval_request(self._request(capa))   # the DELETE path
        capa.refresh_from_db()
        self.assertEqual(capa.approval_status, "NOT_REQUIRED")


class DelegateTakesTheGroupsStageTests(_Approvals):                          # K6

    def test_a_group_member_delegates_into_the_groups_stage(self):
        from Tracker.models import ApprovalDecision
        from Tracker.services.core.approval import submit_approval_response
        member, delegatee, final = self._user("insp-1"), self._user("insp-2"), self._user("mgr")
        # A delegate who can answer approvals (delegate_approval's eligibility).
        self.grant_tenant_permissions(delegatee, self.tenant_a, ['respond_to_approval'])
        g = self._group("QA Inspector", member)
        req = self._request(self._capa(), groups=[(g, 1)], users=[(final, 2)])
        submit_approval_response(req, member, ApprovalDecision.DELEGATED, comments="On leave",
                                 delegate_to=delegatee)
        self.assertEqual(ApproverAssignment.objects.get(approval_request=req, user=delegatee)
                         .sequence_order, 1)


class InboxTurnTests(_Approvals):                                            # K9

    def test_a_mate_from_a_group_the_request_doesnt_ask_doesnt_take_my_turn(self):
        from Tracker.models import ApproverAssignmentSource
        from Tracker.services.core.approval import pending_approvals_for
        me, mate = self._user("multi"), self._user("mate")
        asked = self._group("QA Manager", me)
        self._group("Production Manager", me, mate)   # mine too, but not on the request
        req = self._request(self._capa(), groups=[(asked, 1)])
        ApproverAssignment.objects.create(approval_request=req, user=mate,
                                          assignment_source=ApproverAssignmentSource.CLAIMED)
        mine = pending_approvals_for(ApprovalRequest.objects.all(), me, tenant=self.tenant_a)
        self.assertIn(req, list(mine))


class DelegateOnlyOpenTests(_Approvals):                                     # K10

    def test_a_decided_request_cant_be_delegated(self):
        from Tracker.models import ApprovalDecision
        from Tracker.services.core.approval import submit_approval_response
        member, delegatee = self._user("insp-3"), self._user("insp-4")
        req = self._request(self._capa(), status="APPROVED", users=[(member, 1)])
        with self.assertRaisesMessage(ValidationError, "can't be delegated"):
            submit_approval_response(req, member, ApprovalDecision.DELEGATED, comments="x",
                                     delegate_to=delegatee)


class ProcessCascadeRollsBackTests(_Approvals):                              # plausible

    def test_a_refused_process_approval_leaves_the_request_pending(self):
        from Tracker.models import ApprovalDecision, PartTypes, Processes, ProcessStatus
        from Tracker.services.core.approval import submit_approval_response
        approver = self._user("approver")
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT")
        proc = Processes.objects.create(tenant=self.tenant_a, name="P", part_type=pt,
                                        status=ProcessStatus.PENDING_APPROVAL)
        req = self._request(proc, approval_type="PROCESS_APPROVAL", users=[(approver, 1)])
        with mock.patch("Tracker.services.mes.processes.approve_process",
                        side_effect=ValueError("routing invalid")):
            with self.assertRaises(ValueError):
                submit_approval_response(req, approver, ApprovalDecision.APPROVED, comments="ok")
        req.refresh_from_db()
        self.assertEqual(req.status, "PENDING")


class CloneUnderReviewDocumentTests(_Approvals):                             # K5

    def test_an_in_review_document_clones_as_a_draft(self):
        from django.core.files.base import ContentFile
        from Tracker.models import Documents, PartTypes, Processes
        from Tracker.services.core.documents import clone_current_documents
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT2")
        src = Processes.objects.create(tenant=self.tenant_a, name="Old", part_type=pt)
        dst = Processes.objects.create(tenant=self.tenant_a, name="New", part_type=pt)
        doc = Documents(tenant=self.tenant_a, file_name="wi.pdf", status="UNDER_REVIEW",
                        content_type=ContentType.objects.get_for_model(Processes), object_id=src.pk)
        doc.file.save("wi.pdf", ContentFile(b"%PDF-1.4"), save=False)
        doc.save()
        [clone] = clone_current_documents(source=src, target=dst)
        self.assertEqual(clone.status, "DRAFT")


class AddedStepGoesBetweenItsNeighboursTests(_Approvals):                    # K7

    def test_an_added_step_takes_its_place_and_the_rest_move_down(self):
        from types import SimpleNamespace
        from Tracker.models import PartTypes, Processes, ProcessStep, Steps
        from Tracker.services.change_control.temporary import _make_room
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT3")
        fork = Processes.objects.create(tenant=self.tenant_a, name="Fork", part_type=pt)
        a, b, c, new = (Steps.objects.create(tenant=self.tenant_a, part_type=pt, name=n)
                        for n in ("A", "B", "C", "New"))
        for s, o in ((a, 1), (b, 2), (c, 3)):
            ProcessStep.objects.create(process=fork, step=s, order=o)
        draft_ps = {str(s.identity_id): SimpleNamespace(order=o, step=s)
                    for s, o in ((a, 1), (new, 2), (b, 3), (c, 4))}
        at = _make_room(fork, draft_ps[str(new.identity_id)], draft_ps)
        ProcessStep.objects.create(process=fork, step=new, order=at)
        self.assertEqual([ps.step.name for ps in ProcessStep.objects.filter(process=fork)
                          .select_related("step").order_by("order")], ["A", "New", "B", "C"])
