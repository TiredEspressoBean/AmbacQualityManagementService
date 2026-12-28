"""Approvals and change-control lifecycle hunt, 2026-12-09 (batch 19, A1–A7 and C1).
Each test failed on the code before its fix. A8 is in test_deviation_reach.

A1. Suspended members and inactive users aren't made approvers by a template's role.
A2. A staged template whose role's group is in a stage doesn't deadlock (or crash).
A3. A named approver on a request doesn't hide it from its group.
A4. A withdrawn answer doesn't drop the request from the answerer's inbox.
A5. A delegation names who takes it; it is never a final answer.
A6. Rejecting or cancelling a PCR closes its open approval request.
A7. Withdrawing a request gives a Process or a PCR back to DRAFT.
C1. The current approved version is found through archived approved versions.
"""
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from Tracker.models import (
    ApprovalRequest, ApprovalTemplate, PartTypes, Processes, ProcessStatus, TenantGroup,
    TenantMembership, UserRole,
)
from Tracker.services.core.approval import (
    create_approval_from_template, pending_approvals_for, submit_approval_response,
    withdraw_approval_request, withdraw_response,
)
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_change_control import (
    _make_approved_process, _make_pcr, _make_pcr_template,
)

User = get_user_model()


class _A(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        mk = lambda n: User.objects.create_user(username=n, email=f"{n}@a.test", password="x",  # noqa: E731
                                                 tenant=t)
        self.author, self.eng, self.qa1, self.qa2, self.mgr = (
            mk(n) for n in ("ah-author", "ah-eng", "ah-qa1", "ah-qa2", "ah-mgr"))
        self.qa = TenantGroup.objects.create(tenant=t, name="QA reviewers", is_custom=True)
        UserRole.objects.create(user=self.qa1, group=self.qa)
        UserRole.objects.create(user=self.qa2, group=self.qa)

    def _template(self, **kw):
        kw.setdefault("approval_type", "DOCUMENT_RELEASE")
        return ApprovalTemplate.objects.create(tenant=self.tenant_a, template_name=kw.pop("name", "T"), **kw)

    def _request(self, template):
        return create_approval_from_template(self.qa, template, self.author)

    def _inbox(self, user):
        return set(pending_approvals_for(ApprovalRequest.objects.all(), user, self.tenant_a)
                   .values_list('pk', flat=True))


class RoleApproversAreActiveStaffTests(_A):

    def test_inactive_and_suspended_members_arent_approvers(self):
        User.objects.filter(pk=self.qa2.pk).update(is_active=False)
        gone = User.objects.create_user(username="ah-gone", email="g@a.test", password="x",
                                        tenant=self.tenant_a)
        UserRole.objects.create(user=gone, group=self.qa)
        TenantMembership.objects.update_or_create(
            user=gone, tenant=self.tenant_a, defaults={'status': TenantMembership.Status.SUSPENDED})
        for seq in ("PARALLEL", "SEQUENTIAL"):
            req = self._request(self._template(name=f"Role {seq}", approval_sequence=seq,
                                               approval_flow_type="ALL_REQUIRED",
                                               auto_assign_by_role="QA reviewers"))
            self.assertEqual(set(req.approver_assignments.values_list('user__username', flat=True)),
                             {"ah-qa1@a.test"}, seq)  # username = email


class StagedRoleTemplateTests(_A):

    def _staged(self, flow):
        return self._template(name=f"Staged {flow}", approval_sequence="SEQUENTIAL",
                              approval_flow_type=flow, auto_assign_by_role="QA reviewers",
                              approval_stages=[{"users": [self.eng.id]},
                                               {"groups": [str(self.qa.id)]}])

    def test_all_required_completes(self):
        req = self._request(self._staged("ALL_REQUIRED"))
        for u in (self.eng, self.qa1, self.qa2):
            submit_approval_response(req, u, "APPROVED", comments="ok")
        req.refresh_from_db()
        self.assertEqual(req.status, "APPROVED")

    def test_any_doesnt_trip_the_unique_constraint(self):
        req = self._request(self._staged("ANY"))
        self.assertEqual(req.group_assignments.filter(group=self.qa).count(), 1)


class GroupInboxTests(_A):

    def _parallel(self):
        t = self._template(name="Par", approval_sequence="PARALLEL", approval_flow_type="ANY")
        t.default_groups.add(self.qa)
        t.default_approvers.add(self.eng)
        return self._request(t)

    def test_a_named_approver_doesnt_hide_it_from_the_group(self):
        req = self._parallel()
        self.assertIn(req.pk, self._inbox(self.qa1))

    def test_a_withdrawn_answer_keeps_it_in_the_inbox(self):
        t = self._template(name="Par2", approval_sequence="PARALLEL", approval_flow_type="ALL_REQUIRED")
        t.default_approvers.add(self.eng, self.mgr)
        req = self._request(t)
        r = submit_approval_response(req, self.eng, "APPROVED", comments="ok")
        withdraw_response(r, self.eng, "Saw a typo")
        self.assertIn(req.pk, self._inbox(self.eng))


class DelegationTests(_A):

    def test_a_delegation_without_a_delegate_is_refused(self):
        t = self._template(name="Grp", approval_sequence="PARALLEL", approval_flow_type="ALL_REQUIRED")
        t.default_groups.add(self.qa)
        req = self._request(t)
        with self.assertRaisesMessage(ValidationError, "Choose who to delegate"):
            submit_approval_response(req, self.qa1, "DELEGATED", comments="away")
        req.refresh_from_db()
        self.assertEqual(req.status, "PENDING")

    def test_a_delegation_hands_the_place_over(self):
        t = self._template(name="Named", approval_sequence="PARALLEL", approval_flow_type="ALL_REQUIRED",
                           delegation_policy="OPTIONAL")
        t.default_approvers.add(self.eng)
        req = self._request(t)
        # A delegate who can answer approvals (delegate_approval's eligibility).
        self.grant_tenant_permissions(self.mgr, self.tenant_a, ['respond_to_approval'])
        submit_approval_response(req, self.eng, "DELEGATED", comments="on leave", delegate_to=self.mgr.pk)
        req.refresh_from_db()
        self.assertEqual(req.status, "PENDING")
        self.assertTrue(req.approver_assignments.filter(user=self.mgr).exists())


class TerminalTransitionsCloseRequestsTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pt = PartTypes.objects.create(name='PT19', ID_prefix='P19-')
        self.process, _ = _make_approved_process(self.tenant_a, self.user_a, self.pt)
        _make_pcr_template(self.tenant_a)

    def _submitted(self):
        from Tracker.services.change_control.process_change import propose_process_change
        from Tracker.services.change_control import submit_pcr
        from Tracker.services.mes.steps import add_step_to_process
        pcr, draft = propose_process_change(self.process, user=self.user_a, title='Add a wash',
                                            proposed_change='Wash', justification='Clean',
                                            risk_analysis='None')
        add_step_to_process(draft, order=5, name='Wash')
        ar = submit_pcr(pcr, user=self.user_a)
        pcr.refresh_from_db()
        return pcr, ar

    def test_reject_and_cancel_close_the_request(self):
        from Tracker.services.change_control.process_change import cancel_pcr, reject_pcr
        pcr, ar = self._submitted()
        reject_pcr(pcr, user=self.user_a, reason="Not now")
        ar.refresh_from_db()
        self.assertEqual(ar.status, "CANCELLED")
        pcr2, ar2 = self._submitted()
        cancel_pcr(pcr2, user=self.user_a, reason="Changed plans")
        ar2.refresh_from_db()
        self.assertEqual(ar2.status, "CANCELLED")

    def test_withdrawing_gives_the_pcr_back_to_draft(self):
        pcr, ar = self._submitted()
        withdraw_approval_request(ar, self.user_a, "Need to add a step")
        pcr.refresh_from_db()
        self.assertEqual(pcr.status, "DRAFT")

    def test_withdrawing_gives_the_process_back_to_draft(self):
        tpl, _ = ApprovalTemplate.objects.get_or_create(
            tenant=self.tenant_a, approval_type='PROCESS_APPROVAL',
            defaults={'template_name': 'Process approval'})
        proc = Processes.objects.create(name='New routing', part_type=self.pt,
                                        status=ProcessStatus.PENDING_APPROVAL)
        ar = create_approval_from_template(proc, tpl, self.user_a)
        withdraw_approval_request(ar, self.user_a, "Wrong step order")
        proc.refresh_from_db()
        self.assertEqual(proc.status, ProcessStatus.DRAFT)


class CurrentApprovedThroughArchivedTests(TenantTestCase):

    def test_two_shipped_while_one_is_open(self):
        from Tracker.services.change_control.rebase import find_current_approved
        pt = PartTypes.objects.create(name='PTC1', ID_prefix='C1-')
        v1 = Processes.objects.create(name='R', part_type=pt, status=ProcessStatus.APPROVED,
                                      archived=True, is_current_version=False)
        v2 = Processes.objects.create(name='R', part_type=pt, status=ProcessStatus.APPROVED,
                                      previous_version=v1, version=2, archived=True,
                                      is_current_version=False)
        v3 = Processes.objects.create(name='R', part_type=pt, status=ProcessStatus.APPROVED,
                                      previous_version=v2, version=3)
        self.assertEqual(find_current_approved(v1), v3)
