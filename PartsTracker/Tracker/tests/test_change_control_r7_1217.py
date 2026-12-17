"""Change-control round 7 — 2026-12-17 (batch 54). Each test failed on the code before its
change (batch 53's)."""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError

from Tracker.tests.base import TenantTestCase
# Modules, not classes: a test class imported by name runs its tests here too.
from Tracker.tests import test_change_control as cc, test_change_control_r5_1216 as r5


# --- 1, 2, 3, 7: the order round ---------------------------------------------------------------

class OrderRoundTests(r5._Order):

    def _approved(self, pco, *who):
        from Tracker.services.core.approval import apply_approval_decision_to_content_object
        ar = self._sent(pco)
        self._signed(ar, *who)
        apply_approval_decision_to_content_object(ar, 'APPROVED')
        pco.refresh_from_db()
        return ar

    def test_a_plan_edit_under_approval_is_implementable_once_approved_again(self):      # 1
        from Tracker.services.change_control.process_change import (
            ChangeControlMode, author_pco, implement_pco)
        from Tracker.services.core.approval import apply_approval_decision_to_content_object
        pco = self._order()
        ar = self._sent(pco)
        self._approve(ar, self.approver_1)
        author_pco(pco, user=self.user_a, implementation_plan="Swap it on Tuesday instead")
        # Asked again on the plan as it stands; both sign this time.
        self._signed(ar, self.approver_2, self.user_a)
        apply_approval_decision_to_content_object(ar, 'APPROVED')
        pco.refresh_from_db()
        self.assertEqual(pco.status, 'APPROVED')
        implement_pco(pco, user=self.user_a, migration_disposition='KEEP_ALL',
                      mode=ChangeControlMode.REGULATED)
        pco.refresh_from_db()
        self.assertEqual(pco.status, 'IMPLEMENTED')

    def test_an_identical_re_save_withdraws_nothing(self):                                # 2
        from Tracker.models import RecordEdit
        from Tracker.services.change_control.process_change import author_pco
        pco = self._order()
        ar = self._sent(pco)
        response = self._approve(ar, self.approver_1)
        author_pco(pco, user=self.user_a, implementation_plan=pco.implementation_plan,
                   effective_date=pco.effective_date)
        response.refresh_from_db()
        self.assertEqual(response.decision, 'APPROVED')
        self.assertFalse(RecordEdit.objects.filter(object_id=pco.id).exists())

    def test_neither_approver_of_a_two_person_order_releases_its_notice(self):           # 3
        from Tracker.models import ProcessChangeNotice
        from Tracker.services.change_control.process_change import (
            ChangeControlMode, implement_pco, release_pcn)
        cc._make_pcn_template(self.tenant_a)
        pco = self._order()
        self._approved(pco, self.approver_2, self.user_a)   # approved_by: the latest
        self.assertNotEqual(pco.approved_by_id, self.approver_2.pk)
        pcn = implement_pco(pco, user=self.user_a, migration_disposition='KEEP_ALL',
                            mode=ChangeControlMode.REGULATED)
        self.assertEqual(pcn.status, ProcessChangeNotice.Status.DRAFT)
        with self.assertRaisesMessage(ValueError, "Separation of duties"):
            release_pcn(pcn, user=self.approver_2)

    def test_regulated_the_author_may_sign_their_own_order(self):                        # 7
        from Tracker.services.core.approval import assignable_approvers, self_approval_permitted
        pco = self._order()
        ar = self._sent(pco)
        self.assertEqual(ar.requested_by_id, self.user_a.pk)
        self.assertTrue(self_approval_permitted(ar, self.user_a))
        self.assertIn(self.user_a.pk, {u.pk for u in assignable_approvers(ar, [self.user_a])})

    def test_simplified_the_template_flag_still_governs(self):                            # 7
        from Tracker.models import Tenant
        from Tracker.services.core.approval import self_approval_permitted
        pco = self._order()
        ar = self._sent(pco)
        Tenant.objects.filter(pk=self.tenant_a.pk).update(
            change_control_mode=Tenant.ChangeControlMode.SIMPLIFIED)
        ar.tenant.refresh_from_db()
        self.assertFalse(self_approval_permitted(ar, self.user_a))


# --- 9: the two-person rule on the change request too (user ruling 2026-12-17) -----------------

class TwoPersonRequestTests(r5._Order):

    def test_regulated_the_author_alone_doesnt_approve_the_change(self):
        from Tracker.models import ProcessChangeRequest
        from Tracker.services.core.approval import apply_approval_decision_to_content_object
        pcr, ar = self._submitted_pcr()
        self._signed(ar, self.user_a)
        with self.assertRaisesMessage(ValidationError, "Two-person rule: the change"):
            apply_approval_decision_to_content_object(ar, 'APPROVED')
        pcr.refresh_from_db()
        self.assertEqual(pcr.status, ProcessChangeRequest.Status.SUBMITTED)

    def test_regulated_the_author_and_another_approve_the_change(self):
        from Tracker.services.core.approval import apply_approval_decision_to_content_object
        pcr, ar = self._submitted_pcr()
        self._signed(ar, self.user_a, self.approver_1)
        apply_approval_decision_to_content_object(ar, 'APPROVED')
        pcr.refresh_from_db()
        self.assertEqual(pcr.status, 'APPROVED')

    def test_regulated_the_authors_completing_signature_is_refused_at_signing(self):
        # ANY: the author's own answer would complete the request. Refused at signing, the
        # request never reads APPROVED over a change still under review.
        from Tracker.models import ApprovalRequest, ApprovalResponse, ApprovalTemplate, ProcessChangeRequest
        tpl = ApprovalTemplate.default_for('PCR_APPROVAL')
        tpl.approval_flow_type = 'ANY'
        tpl.save(update_fields=['approval_flow_type'])
        tpl.default_approvers.set([self.user_a, self.approver_1])
        pcr, ar = self._submitted_pcr()
        with self.assertRaisesMessage(ValidationError, "Two-person rule: the change"):
            ApprovalResponse.submit_response(approval_request=ar, approver=self.user_a,
                                             decision='APPROVED', comments='I wrote it, it is right')
        ar = ApprovalRequest.objects.get(pk=ar.pk)
        pcr.refresh_from_db()
        self.assertEqual((ar.status, pcr.status), ('PENDING', ProcessChangeRequest.Status.SUBMITTED))
        self.assertFalse(ar.responses.exists())
        # Someone else's answer completes it.
        ApprovalResponse.submit_response(approval_request=ar, approver=self.approver_1,
                                         decision='APPROVED', comments='ok')
        pcr.refresh_from_db()
        self.assertEqual(pcr.status, 'APPROVED')

    def test_regulated_the_order_authors_completing_signature_is_refused_at_signing(self):
        from Tracker.models import ApprovalRequest, ApprovalResponse, ApprovalTemplate
        tpl = ApprovalTemplate.default_for('PCO_APPROVAL')
        tpl.approval_flow_type = 'ANY'
        tpl.save(update_fields=['approval_flow_type'])
        tpl.default_approvers.set([self.user_a, self.approver_2])
        pco = self._order()
        ar = self._sent(pco)
        with self.assertRaisesMessage(ValidationError, "Two-person rule: the order"):
            ApprovalResponse.submit_response(approval_request=ar, approver=self.user_a,
                                             decision='APPROVED', comments='I wrote the plan, it is right')
        ar = ApprovalRequest.objects.get(pk=ar.pk)
        pco.refresh_from_db()
        self.assertEqual((ar.status, pco.status), ('PENDING', 'DRAFT'))

    def test_regulated_the_author_may_sign_their_own_change(self):
        from Tracker.services.core.approval import assignable_approvers, self_approval_permitted
        _, ar = self._submitted_pcr()
        self.assertEqual(ar.requested_by_id, self.user_a.pk)
        self.assertTrue(self_approval_permitted(ar, self.user_a))
        self.assertIn(self.user_a.pk, {u.pk for u in assignable_approvers(ar, [self.user_a])})

    def test_simplified_the_author_approves_the_change_alone(self):
        from Tracker.models import Tenant
        from Tracker.services.change_control import approve_pcr
        from Tracker.services.change_control.process_change import ChangeControlMode
        Tenant.objects.filter(pk=self.tenant_a.pk).update(
            change_control_mode=Tenant.ChangeControlMode.SIMPLIFIED)
        self.tenant_a.refresh_from_db()
        pcr, _ = self._submitted_pcr()
        approve_pcr(pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        pcr.refresh_from_db()
        self.assertEqual(pcr.status, 'APPROVED')


# --- 4: a retired version with running work orders owns its steps -------------------------------

class RetiredOwnerTests(TenantTestCase):

    def test_a_retired_version_with_open_work_orders_owns_its_step(self):                # 4
        from Tracker.models import PartTypes, Processes, WorkOrderStatus
        from Tracker.services.change_control.routing_lock import released_owner
        pt = PartTypes.objects.create(name='R7', ID_prefix='R7-')
        old, step = cc._make_approved_process(self.tenant_a, self.user_a, pt)
        Processes.objects.filter(pk=old.pk).update(archived=True)
        wo = cc._make_workorder(self.tenant_a, old, erp='WO-R7-4')
        self.assertEqual(released_owner(step).pk, old.pk)
        # Its work done, the retired version lets go.
        type(wo).objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.COMPLETED)
        self.assertIsNone(released_owner(step))


# --- 5: a refused change judged on the row as stored ---------------------------------------------

class CascadeRefusalTests(cc.RegulatedModeEndToEndTestCase):

    def test_a_refusal_after_the_status_was_set_in_memory_is_still_refused(self):        # 5
        from Tracker.models import ApprovalResponse, ProcessChangeRequest
        from Tracker.services.core.approval import apply_approval_decision_to_content_object
        pcr, ar = self._submitted_pcr()
        # Signatures without the signal that completes the request: the cascade under test
        # is the one run below, with approve_pcr failing.
        ApprovalResponse.objects.bulk_create([
            ApprovalResponse(tenant=ar.tenant, approval_request=ar, approver=who, decision='APPROVED')
            for who in (self.approver_1, self.approver_2)])
        pcr.refresh_from_db()
        self.assertEqual(pcr.status, ProcessChangeRequest.Status.SUBMITTED)

        def fails_after_setting(obj, **kw):
            obj.status = ProcessChangeRequest.Status.APPROVED     # as approve_pcr does
            raise ValueError("Another open draft of this routing is ahead of it.")

        with mock.patch("Tracker.services.change_control.process_change.approve_pcr",
                        side_effect=fails_after_setting):
            with self.assertRaisesMessage(ValidationError, "Another open draft"):
                apply_approval_decision_to_content_object(ar, 'APPROVED')
        pcr.refresh_from_db()
        self.assertEqual(pcr.status, ProcessChangeRequest.Status.SUBMITTED)


# --- 6: the line in force, however long --------------------------------------------------------

class LongLineTests(TenantTestCase):

    def test_a_line_past_a_hundred_versions_still_reads_its_head(self):                  # 6
        from Tracker.models import PartTypes, Processes, ProcessStatus
        from Tracker.services.change_control.rebase import find_current_approved
        pt = PartTypes.objects.create(name='R7L', ID_prefix='R7L-')
        root = prev = Processes.objects.create(name='Long', part_type=pt, version=1,
                                               status=ProcessStatus.DEPRECATED,
                                               is_current_version=False)
        for v in range(2, 106):
            prev = Processes.objects.create(name='Long', part_type=pt, version=v,
                                            previous_version=prev,
                                            status=ProcessStatus.DEPRECATED,
                                            is_current_version=False)
        Processes.objects.filter(pk=prev.pk).update(status=ProcessStatus.APPROVED,
                                                    is_current_version=True)
        self.assertEqual(find_current_approved(root).pk, prev.pk)


# --- 8: an ended temporary change isn't implemented (user ruling 2026-12-17) -------------------

class EndedTemporaryChangeTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.models import PartTypes
        from Tracker.services.core.clock import tenant_today
        self.pt = PartTypes.objects.create(name='R7T', ID_prefix='R7T-')
        self.baseline, _ = cc._make_approved_process(self.tenant_a, self.user_a, self.pt)
        cc._make_pcr_template(self.tenant_a)
        cc._make_pco_template(self.tenant_a)
        cc._make_pcn_template(self.tenant_a)
        self.wo = cc._make_workorder(self.tenant_a, self.baseline, erp='WO-R7-8')
        self.today = tenant_today(self.tenant_a.id)

    def _approved_temporary(self):
        from Tracker.services.change_control import approve_pcr, submit_pcr
        from Tracker.services.change_control.process_change import (
            ChangeControlMode, propose_process_change)
        # Proposed with a draft that changes something, as the Propose Change flow does.
        pcr, draft = propose_process_change(
            self.baseline, user=self.user_a, title='Alternate fixture',
            proposed_change='c', justification='c', risk_analysis='c')
        draft.name = 'Injector Assembly (alternate fixture)'
        draft.save(update_fields=['name'])
        pcr.is_temporary = True
        pcr.temporary_until = self.today + timedelta(days=14)
        pcr.save(update_fields=['is_temporary', 'temporary_until'])
        submit_pcr(pcr, user=self.user_a)
        return pcr, approve_pcr(pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)

    def _ended(self, pcr, on):
        type(pcr).objects.filter(pk=pcr.pk).update(temporary_until=on)
        pcr.refresh_from_db()

    def test_implementing_after_the_end_date_is_refused(self):
        from Tracker.services.change_control import implement_pco
        from Tracker.services.change_control.process_change import ChangeControlMode
        pcr, pco = self._approved_temporary()
        yesterday = self.today - timedelta(days=1)
        self._ended(pcr, yesterday)
        pco.refresh_from_db()
        with self.assertRaisesMessage(ValueError, f"Its end date ({yesterday:%Y-%m-%d}) has passed"):
            implement_pco(pco, user=self.user_a, migration_disposition='MIGRATE_SELECTED',
                          selected_workorder_ids=[self.wo.id], mode=ChangeControlMode.SIMPLIFIED)
        pco.refresh_from_db()
        self.assertEqual(pco.status, 'APPROVED')
        self.wo.refresh_from_db()
        self.assertEqual(self.wo.process_id, self.baseline.pk)

    def test_the_order_shows_it_ended_before_implement(self):
        from Tracker.serializers.change_control import ProcessChangeOrderSerializer
        pcr, pco = self._approved_temporary()
        self.assertIsNone(ProcessChangeOrderSerializer(pco).data['temporary_ended'])
        self._ended(pcr, self.today - timedelta(days=1))
        pco.refresh_from_db()
        self.assertIn("has passed", ProcessChangeOrderSerializer(pco).data['temporary_ended'])

    def _new_version(self, pcr, days=30):
        from Tracker.services.change_control.temporary import new_version_with_end_date
        return new_version_with_end_date(pcr, user=self.user_a,
                                         temporary_until=self.today + timedelta(days=days),
                                         reason="Supplier slipped a month")

    def test_a_new_version_carries_the_proposal_with_the_new_date(self):
        pcr, pco = self._approved_temporary()
        self._ended(pcr, self.today - timedelta(days=1))
        new = self._new_version(pcr)
        pcr.refresh_from_db()
        pco.refresh_from_db()
        self.assertEqual((new.version, new.previous_version_id, new.status),
                         (2, pcr.pk, 'DRAFT'))
        self.assertEqual(new.artifact_number, pcr.artifact_number)
        self.assertEqual(new.temporary_until, self.today + timedelta(days=30))
        self.assertEqual((new.draft_process_version_id, new.title, new.is_temporary),
                         (pcr.draft_process_version_id, pcr.title, True))
        self.assertEqual((pcr.status, pco.status), ('CANCELLED', 'CANCELLED'))
        self.assertEqual(pcr.superseded_by_request_id, new.pk)
        self.assertFalse(pcr.is_current_version)
        # From either end: the base walk dropped a temporary change's versions.
        self.assertEqual([v.pk for v in new.get_version_history()], [pcr.pk, new.pk])
        self.assertEqual([v.pk for v in pcr.get_version_history()], [pcr.pk, new.pk])

    def test_a_second_new_version_from_the_old_one_is_refused(self):
        pcr, _ = self._approved_temporary()
        self._ended(pcr, self.today - timedelta(days=1))
        self._new_version(pcr)
        pcr.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "already has version 2"):
            self._new_version(pcr, days=40)

    def test_the_old_version_is_neither_approved_nor_implemented_after(self):
        from Tracker.services.change_control import approve_pcr, implement_pco
        from Tracker.services.change_control.process_change import ChangeControlMode
        pcr, pco = self._approved_temporary()
        self._ended(pcr, self.today - timedelta(days=1))
        self._new_version(pcr)
        pcr.refresh_from_db()
        pco.refresh_from_db()
        with self.assertRaises(ValueError):
            implement_pco(pco, user=self.user_a, migration_disposition='MIGRATE_SELECTED',
                          selected_workorder_ids=[self.wo.id], mode=ChangeControlMode.SIMPLIFIED)
        with self.assertRaises(ValueError):
            approve_pcr(pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)

    def test_the_new_version_is_approved_again_then_implemented(self):
        from Tracker.services.change_control import approve_pcr, implement_pco, submit_pcr
        from Tracker.services.change_control.process_change import ChangeControlMode
        pcr, _ = self._approved_temporary()
        self._ended(pcr, self.today - timedelta(days=1))
        new = self._new_version(pcr)
        submit_pcr(new, user=self.user_a)
        order = approve_pcr(new, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        self.assertEqual(order.request_id, new.pk)
        implement_pco(order, user=self.user_a, migration_disposition='MIGRATE_SELECTED',
                      selected_workorder_ids=[self.wo.id], mode=ChangeControlMode.SIMPLIFIED)
        self.wo.refresh_from_db()
        self.assertEqual(self.wo.process_id, new.draft_process_version_id)

    def test_only_an_ended_change_takes_a_new_version(self):
        pcr, _ = self._approved_temporary()
        with self.assertRaisesMessage(ValueError, "end date has passed"):
            self._new_version(pcr)

    def test_the_new_end_date_is_after_today(self):
        pcr, _ = self._approved_temporary()
        self._ended(pcr, self.today - timedelta(days=1))
        with self.assertRaisesMessage(ValueError, "must end after today"):
            self._new_version(pcr, days=0)

    def test_a_new_york_evening_on_its_last_day_is_still_in_force(self):
        # 20:00 in New York on the 10th is the 11th in UTC: the change ends on the 10th,
        # its last day, and is still implementable that evening.
        from Tracker.models import Tenant
        from Tracker.services.change_control.temporary import ended_before_implement
        Tenant.objects.filter(pk=self.tenant_a.pk).update(default_timezone='America/New_York')
        pcr, _ = self._approved_temporary()
        pcr.tenant.refresh_from_db()
        evening = datetime(2026, 12, 10, 20, 0, tzinfo=ZoneInfo('America/New_York'))
        with mock.patch("django.utils.timezone.now", return_value=evening):
            self._ended(pcr, evening.date())
            self.assertIsNone(ended_before_implement(pcr))
            self._ended(pcr, evening.date() - timedelta(days=1))
            self.assertIsNotNone(ended_before_implement(pcr))
