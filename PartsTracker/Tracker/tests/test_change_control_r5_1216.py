"""Change-control round 5 — 2026-12-16 (batch 44). Each test failed on the code before its
change."""
from django.core.exceptions import PermissionDenied, ValidationError

from Tracker.tests.base import TenantTestCase
# Modules, not classes: a test class imported by name runs its tests here too.
from Tracker.tests import test_change_control as cc, test_change_control_r3_1210 as r3


class _Order(cc.RegulatedModeEndToEndTestCase):

    def _order(self):
        from Tracker.models import ApprovalResponse
        from Tracker.services.change_control.process_change import author_pco
        pcr, ar = self._submitted_pcr()
        for who in (self.approver_1, self.approver_2):
            ApprovalResponse.submit_response(approval_request=ar, approver=who,
                                             decision='APPROVED', comments='ok')
        pcr.refresh_from_db()
        pco = pcr.order
        author_pco(pco, user=self.user_a, implementation_plan="Swap the fixture on Monday")
        pco.refresh_from_db()
        return pco

    def _sent(self, pco):
        from Tracker.services.change_control.process_change import approve_pco
        return approve_pco(pco, user=self.user_a)

    def _approve(self, ar, who):
        from Tracker.models import ApprovalResponse
        return ApprovalResponse.objects.create(tenant=ar.tenant, approval_request=ar,
                                               approver=who, decision='APPROVED')

    def _signed(self, ar, *who):
        """Signatures recorded in this order, with no signal completing the request
        between them; the test then runs the cascade itself."""
        from datetime import timedelta
        from django.utils import timezone
        from Tracker.models import ApprovalResponse
        start = timezone.now() - timedelta(minutes=len(who))
        ApprovalResponse.objects.bulk_create([
            ApprovalResponse(tenant=ar.tenant, approval_request=ar, approver=u, decision='APPROVED',
                             created_at=start + timedelta(minutes=i),
                             decision_date=start + timedelta(minutes=i))
            for i, u in enumerate(who)])


# --- 1: late edits withdraw the order's approvals -------------------------------------------

class OrderRoundRefreshTests(_Order):

    def test_editing_the_draft_while_the_order_is_under_approval_withdraws_it(self):
        pco = self._order()
        ar = self._sent(pco)
        response = self._approve(ar, self.approver_1)
        draft = pco.draft_process_version
        with self.captureOnCommitCallbacks(execute=True):
            draft.name = 'Regulated Proc (renamed again)'
            draft.save(update_fields=['name'])
        response.refresh_from_db()
        self.assertEqual(response.decision, 'WITHDRAWN')

    def test_editing_the_plan_while_the_order_is_under_approval_withdraws_it(self):
        from Tracker.services.change_control.process_change import author_pco
        pco = self._order()
        ar = self._sent(pco)
        response = self._approve(ar, self.approver_1)
        author_pco(pco, user=self.user_a, implementation_plan="Swap it on Tuesday instead")
        response.refresh_from_db()
        self.assertEqual(response.decision, 'WITHDRAWN')


# --- 2: the two-person rule ------------------------------------------------------------------

class TwoPersonRuleTests(_Order):

    def test_regulated_another_then_the_author_approves_the_order(self):
        # Whatever the signing order: the old final-approver check refused an order its
        # author signed last.
        from Tracker.services.core.approval import apply_approval_decision_to_content_object
        pco = self._order()
        ar = self._sent(pco)
        self._signed(ar, self.approver_2, self.user_a)    # the author signs last
        apply_approval_decision_to_content_object(ar, 'APPROVED')
        pco.refresh_from_db()
        self.assertEqual(pco.status, 'APPROVED')

    def test_regulated_author_only_is_refused(self):
        from Tracker.services.core.approval import apply_approval_decision_to_content_object
        pco = self._order()
        ar = self._sent(pco)
        self._signed(ar, self.user_a)
        with self.assertRaisesMessage(ValidationError, "Two-person rule"):
            apply_approval_decision_to_content_object(ar, 'APPROVED')

    def test_simplified_author_alone_approves(self):
        from Tracker.models import Tenant
        from Tracker.services.change_control.process_change import mark_pco_approved
        pco = self._order()
        Tenant.objects.filter(pk=self.tenant_a.pk).update(
            change_control_mode=Tenant.ChangeControlMode.SIMPLIFIED)
        pco.tenant.refresh_from_db()
        mark_pco_approved(pco, user=self.user_a)
        pco.refresh_from_db()
        self.assertEqual(pco.status, 'APPROVED')


# --- 3, 4, 5, 8: delegation, claiming, notices, the stage card ---------------------------------

class SeatsAndStagesTests(r3.DelegationTests):

    def test_a_member_whose_group_is_covered_has_no_seat_to_delegate(self):               # 3
        from Tracker.models import ApprovalResponse, ApproverAssignment
        from Tracker.services.core.approval import delegate_approval
        req = self._request(sequence_type='SEQUENTIAL')
        ApproverAssignment.objects.create(approval_request=req, user=self.alice,
                                          is_required=True, sequence_order=0)  # covers QA
        with self.assertRaises(PermissionDenied):
            delegate_approval(ApprovalResponse(tenant=self.tenant_a, approval_request=req,
                                               approver=self.carol), self.bob, "On leave")
        self.assertFalse(req.approver_assignments.filter(user=self.bob).exists())

    def test_the_requester_cant_claim_their_own_sequential_stage(self):                   # 4
        from Tracker.models import UserRole
        from Tracker.services.core.approval import claim_approval
        UserRole.objects.create(user=self.requester, group=self.qa)
        req = self._request(sequence_type='SEQUENTIAL')
        with self.assertRaises(PermissionDenied):
            claim_approval(req, self.requester)

    def test_the_requester_isnt_waited_on_for_their_own_request(self):                   # 5
        from Tracker.models import UserRole
        from Tracker.services.core.approval_stages import pending_users
        UserRole.objects.create(user=self.requester, group=self.qa)
        req = self._request(sequence_type='SEQUENTIAL')
        self.assertNotIn(self.requester.pk, {u.pk for u in pending_users(req)})

    def test_a_bound_seat_doesnt_show_another_group_covered(self):                       # 8
        # Since change-control round 6, 4c a member of a routed group isn't a delegate, so
        # the bound seat is Bob's (not in Ops) and Ops waits on a member of its own.
        from Tracker.models import GroupApproverAssignment, TenantGroup, User, UserRole
        from Tracker.services.core.approval_stages import describe
        ops = TenantGroup.objects.create(tenant=self.tenant_a, name="T-Ops5", is_custom=True)
        dave = User.objects.create_user(username="dave5", password="pw", tenant=self.tenant_a)
        UserRole.objects.create(user=dave, group=ops)
        req = self._request(sequence_type='SEQUENTIAL')
        GroupApproverAssignment.objects.create(approval_request=req, group=ops, sequence_order=0)
        self._delegate(req, self.alice, self.bob)          # Bob covers QA for Alice
        [stage] = describe(req)
        ops_row = next(r for r in stage['members'] if r['kind'] == 'group' and r['name'] == 'T-Ops5')
        self.assertNotEqual(ops_row['status'], 'COVERED')


# --- 6, 7, 9, 10, 12: versions, the diff, approving, forks --------------------------------------

class VersionsAndDiffTests(TenantTestCase):

    def _pt(self):
        from Tracker.models import PartTypes
        return PartTypes.objects.create(name='R5', ID_prefix='R5-')

    def test_a_deprecated_successor_is_the_lines_version_in_force(self):                  # 6
        from Tracker.models import Processes, ProcessStatus
        from Tracker.services.change_control.rebase import find_current_approved
        pt = self._pt()
        a = Processes.objects.create(name='Line', part_type=pt, status=ProcessStatus.APPROVED,
                                     is_current_version=False)
        b = Processes.objects.create(name='Line', part_type=pt, status=ProcessStatus.DEPRECATED,
                                     previous_version=a, version=2, is_current_version=True)
        self.assertEqual(find_current_approved(a).pk, b.pk)

    def test_the_sampling_diff_names_the_characteristic_by_label(self):                   # 7
        from Tracker.models import MeasurementDefinition, SamplingRuleSet, Steps
        from Tracker.services.change_control.diff import _sampling_text
        pt = self._pt()
        texts = []
        for n in (1, 2):
            step = Steps.objects.create(name=f'Inspect {n}', part_type=pt)
            od = MeasurementDefinition.objects.create(step=step, label='OD', type='NUMERIC', nominal=5)
            rs = SamplingRuleSet.objects.create(part_type=pt, step=step, name=f'Plan {n}',
                                                strategy='Z19', variables_characteristic=od)
            texts.append(_sampling_text(rs))
        self.assertEqual(texts[0], texts[1])

    def test_an_archived_draft_isnt_approved(self):                                       # 9
        from Tracker.models import Processes, ProcessStatus, ProcessStep, Steps
        from Tracker.services.mes.processes import approve_process
        pt = self._pt()
        draft = Processes.objects.create(name='Dead draft', part_type=pt, status=ProcessStatus.DRAFT,
                                         archived=True)
        ProcessStep.objects.create(process=draft, step=Steps.objects.create(name='S', part_type=pt), order=1)
        cc._add_terminal(draft, pt)
        with self.assertRaisesMessage(ValueError, "archived"):
            approve_process(draft, self.user_a)

    def test_a_definition_edit_keeps_the_steps_requirement_on_it(self):                   # 10
        from Tracker.models import MeasurementDefinition, StepMeasurementRequirement, Steps
        pt = self._pt()
        step = Steps.objects.create(name='Gauge', part_type=pt)
        od = MeasurementDefinition.objects.create(step=step, label='OD', type='NUMERIC', nominal=5)
        req = StepMeasurementRequirement.objects.create(step=step, measurement=od)
        new = od.create_new_version(user=self.user_a, change_description='retolerance',
                                    upper_tol=1)
        req.refresh_from_db()
        self.assertEqual(req.measurement_id, new.pk)

    def test_a_step_fork_repoints_its_decision_edges_measurement(self):                   # 12
        from Tracker.models import (EdgeType, MeasurementDefinition, Processes, ProcessStatus,
                                    ProcessStep, StepEdge, Steps)
        from Tracker.services.mes.steps import create_new_step_version
        pt = self._pt()
        draft = Processes.objects.create(name='Draft', part_type=pt, status=ProcessStatus.DRAFT)
        check = Steps.objects.create(name='Check', part_type=pt)
        nxt = Steps.objects.create(name='Next', part_type=pt)
        ProcessStep.objects.create(process=draft, step=check, order=1)
        ProcessStep.objects.create(process=draft, step=nxt, order=2)
        od = MeasurementDefinition.objects.create(step=check, label='OD', type='NUMERIC', nominal=5)
        edge = StepEdge.objects.create(process=draft, from_step=check, to_step=nxt,
                                       edge_type=EdgeType.DEFAULT, condition_measurement=od,
                                       condition_operator='gte', condition_value=5)
        fork = create_new_step_version(check, user=self.user_a, change_description='edit',
                                       process=draft)
        edge.refresh_from_db()
        self.assertEqual(edge.condition_measurement.step_id, fork.pk)
