"""Change-control round 6 — 2026-12-16 (batch 49). Each test failed on the code before its
change (batch 48's)."""
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError

from Tracker.tests.base import TenantTestCase
# Modules, not classes: a test class imported by name runs its tests here too.
from Tracker.tests import test_change_control_r3_1210 as r3, test_change_control_r5_1216 as r5


# --- 1, 2: cloned documents ------------------------------------------------------------------

class ClonedDocumentTests(TenantTestCase):

    def _doc(self, owner, version, status, previous=None, current=True):
        from django.core.files.base import ContentFile
        from Tracker.models import Documents, Processes
        doc = Documents(tenant=self.tenant_a, file_name=f"wi-v{version}.pdf", status=status,
                        version=version, previous_version=previous, is_current_version=current,
                        content_type=ContentType.objects.get_for_model(Processes), object_id=owner.pk)
        doc.file.save(f"wi-v{version}.pdf", ContentFile(b"%PDF-1.4"), save=False)
        doc.save()
        return doc

    def _processes(self):
        from Tracker.models import PartTypes, Processes
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT-R6")
        return (Processes.objects.create(tenant=self.tenant_a, name="Old", part_type=pt),
                Processes.objects.create(tenant=self.tenant_a, name="New", part_type=pt))

    def test_releasing_the_draft_clone_leaves_one_revision_in_force(self):            # 1
        from Tracker.models import Documents
        from Tracker.services.core.documents import clone_current_documents, release_document
        src, dst = self._processes()
        v2 = self._doc(src, 2, "RELEASED", current=False)
        self._doc(src, 3, "DRAFT", previous=v2)
        clones = clone_current_documents(source=src, target=dst)
        draft = next(c for c in clones if c.is_current_version)
        Documents.objects.filter(pk=draft.pk).update(status="APPROVED")
        release_document(Documents.objects.get(pk=draft.pk), self.user_a)
        self.assertEqual(Documents.objects.in_force().filter(object_id=dst.pk).count(), 1)

    def test_an_approved_unreleased_revision_brings_its_released_predecessor(self):    # 2
        from Tracker.services.core.documents import clone_current_documents
        src, dst = self._processes()
        v2 = self._doc(src, 2, "RELEASED", current=False)
        self._doc(src, 3, "APPROVED", previous=v2)
        clones = clone_current_documents(source=src, target=dst)
        self.assertEqual(sorted(c.status for c in clones), ["APPROVED", "RELEASED"])


# --- 3, 7, 8: the order round -------------------------------------------------------------------

class OrderRoundTests(r5._Order):

    def test_a_plan_edit_withdraws_an_order_without_a_draft(self):                     # 3
        from Tracker.models import ProcessChangeOrder
        from Tracker.services.change_control.process_change import author_pco
        pco = self._order()
        ar = self._sent(pco)
        response = self._approve(ar, self.approver_1)
        # An extension order has no draft: the plan is all its approval covers.
        ProcessChangeOrder.objects.filter(pk=pco.pk).update(draft_process_version=None)
        pco.refresh_from_db()
        author_pco(pco, user=self.user_a, implementation_plan="Extend to March instead")
        response.refresh_from_db()
        self.assertEqual(response.decision, 'WITHDRAWN')

    def test_implementation_refuses_a_plan_changed_since_approval(self):               # 3
        from Tracker.models import ProcessChangeOrder
        from Tracker.services.change_control.process_change import ChangeControlMode, implement_pco
        from Tracker.services.core.approval import apply_approval_decision_to_content_object
        pco = self._order()
        ar = self._sent(pco)
        self._signed(ar, self.approver_2, self.user_a)
        apply_approval_decision_to_content_object(ar, 'APPROVED')
        ProcessChangeOrder.objects.filter(pk=pco.pk).update(implementation_plan="Something else")
        pco.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "plan has changed"):
            implement_pco(pco, user=self.user_a, migration_disposition='KEEP_ALL',
                          mode=ChangeControlMode.REGULATED)

    def test_an_emptied_order_isnt_sent_for_approval(self):                            # 7
        # Reviewed with content; its draft emptied since (the draft's diff now reads empty).
        pco = self._order()
        with mock.patch("Tracker.services.change_control.process_change.compute_process_diff",
                        return_value={}):
            with self.assertRaisesMessage(ValueError, "nothing to approve"):
                self._sent(pco)

    def test_an_order_isnt_sent_for_approval_twice(self):                              # 8
        pco = self._order()
        self._sent(pco)
        pco.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "already waiting"):
            self._sent(pco)


# --- 4: delegation is the exact seat -------------------------------------------------------------

class ExactSeatTests(r3.DelegationTests):

    def test_a_named_seat_covering_two_groups_hands_both_on(self):                     # 4a
        from Tracker.models import ApproverAssignment, GroupApproverAssignment, TenantGroup, UserRole
        from Tracker.services.core.approval_stages import _members, _unclaimed_groups, stages
        ops = TenantGroup.objects.create(tenant=self.tenant_a, name="T-Ops6", is_custom=True)
        UserRole.objects.create(user=self.alice, group=ops)
        req = self._request(sequence_type='SEQUENTIAL')
        GroupApproverAssignment.objects.create(approval_request=req, group=ops, sequence_order=0)
        ApproverAssignment.objects.create(approval_request=req, user=self.alice,
                                          is_required=True, sequence_order=0)
        self._delegate(req, self.alice, self.bob)
        [stage] = stages(req)
        self.assertEqual(_unclaimed_groups(stage, _members(stage.group_ids)), [])

    def test_a_requester_who_cant_decide_cant_hand_a_seat_on(self):                    # 4b
        from Tracker.models import UserRole
        UserRole.objects.create(user=self.requester, group=self.qa)
        req = self._request(sequence_type='SEQUENTIAL')
        with self.assertRaises(PermissionDenied):
            self._delegate(req, self.requester, self.bob)

    def test_a_member_of_a_routed_group_isnt_a_delegate(self):                         # 4c
        req = self._request(sequence_type='SEQUENTIAL')
        with self.assertRaisesMessage(ValidationError, "routed to"):
            self._delegate(req, self.alice, self.carol)


# --- 5, 6: the diff and version history -----------------------------------------------------------

class DiffAndHistoryTests(TenantTestCase):

    def test_a_new_version_of_a_work_centre_isnt_a_change(self):                       # 5
        from Tracker.models import PartTypes, Steps, WorkCenter
        from Tracker.services.change_control.diff import _diff_scalars
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT-WC")
        wc = WorkCenter.objects.create(tenant=self.tenant_a, name="Bench")
        wc2 = wc.create_new_version(user=self.user_a, change_description="new rate", name="Bench")
        a = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Op", work_center=wc)
        b = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Op", work_center=wc2)
        self.assertEqual(_diff_scalars(a, b, ("work_center_id",)), {})

    def test_an_open_draft_fork_isnt_the_steps_history(self):                          # 6
        from Tracker.models import PartTypes, Processes, ProcessStatus, ProcessStep, Steps
        from Tracker.services.mes.steps import create_new_step_version
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT-H")
        check = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Check")
        live = Processes.objects.create(tenant=self.tenant_a, name="Live", part_type=pt,
                                        status=ProcessStatus.APPROVED)
        ProcessStep.objects.create(process=live, step=check, order=1)
        draft = Processes.objects.create(tenant=self.tenant_a, name="Draft", part_type=pt,
                                         status=ProcessStatus.DRAFT, previous_version=live, version=2)
        ProcessStep.objects.create(process=draft, step=check, order=1)
        create_new_step_version(check, user=self.user_a, change_description="edit", process=draft)
        check.refresh_from_db()
        self.assertEqual([s.pk for s in check.get_version_history()], [check.pk])
