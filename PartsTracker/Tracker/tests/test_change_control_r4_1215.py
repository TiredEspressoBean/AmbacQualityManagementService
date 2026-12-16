"""Change-control hunt round 4 — 2026-12-15 (batch 35). Each test failed on the code
before its fix. (Item 1, a rejected CAPA plan, is in test_capa_plan_gate through the
real cascade.)"""
from Tracker.tests.base import TenantTestCase
# Modules, not classes: a test class imported by name runs its tests here too.
from Tracker.tests import test_change_control as cc, test_change_control_r3_1210 as r3


# --- 2: the delegate takes exactly the delegator's seat -------------------------------------

class ExactSeatTests(r3.DelegationTests):
    """On round 3's delegation fixture (its own tests run here too)."""

    def _status(self, req):
        req.refresh_from_db()
        return req.status

    def test_a_sole_members_named_seat_hands_on_the_group(self):                       # 2a
        from Tracker.models import ApproverAssignment, UserRole
        from Tracker.services.core.approval import submit_approval_response
        UserRole.objects.filter(user=self.carol, group=self.qa).delete()   # Alice alone in QA
        req = self._request(sequence_type='SEQUENTIAL')
        ApproverAssignment.objects.create(approval_request=req, user=self.alice,
                                          is_required=True, sequence_order=0)
        self._delegate(req, self.alice, self.bob)
        submit_approval_response(req, self.bob, 'APPROVED', comments="ok")
        self.assertEqual(self._status(req), 'APPROVED')

    def test_the_delegate_fills_one_seat_not_two(self):                                 # 2b
        # Since change-control round 6, 4c: a member of another group routed on the
        # request isn't a delegate at all — handed QA's seat, Bob would also cover Ops.
        from django.core.exceptions import ValidationError
        from Tracker.models import GroupApproverAssignment, TenantGroup, User, UserRole
        ops = TenantGroup.objects.create(tenant=self.tenant_a, name="T-Ops", is_custom=True)
        dave = User.objects.create_user(username="dave", password="pw", tenant=self.tenant_a)
        for u in (self.bob, dave):
            UserRole.objects.create(user=u, group=ops)
        req = self._request(sequence_type='SEQUENTIAL')
        GroupApproverAssignment.objects.create(approval_request=req, group=ops, sequence_order=0)
        with self.assertRaisesMessage(ValidationError, "routed to"):
            self._delegate(req, self.alice, self.bob)

    def test_no_hand_off_back_to_the_delegator(self):                                   # 2c
        from django.core.exceptions import ValidationError
        req = self._request()
        self._delegate(req, self.alice, self.bob)
        with self.assertRaisesMessage(ValidationError, "already an approver"):
            self._delegate(req, self.bob, self.alice, reason="Back to you")

    def test_an_optional_seat_stays_optional(self):                                     # 2d
        # Since round 5, 3: a group-only member whose group is already covered (Carol,
        # named, is in QA) holds no live seat — nothing is added; Carol's answer decides.
        from django.core.exceptions import PermissionDenied
        from Tracker.models import ApproverAssignment
        from Tracker.services.core.approval import submit_approval_response
        req = self._request()
        ApproverAssignment.objects.create(approval_request=req, user=self.carol, is_required=True)
        with self.assertRaises(PermissionDenied):
            self._delegate(req, self.alice, self.bob)   # a group-only member of a parallel request
        self.assertFalse(ApproverAssignment.objects.filter(approval_request=req, user=self.bob).exists())
        submit_approval_response(req, self.carol, 'APPROVED', comments="ok")
        self.assertEqual(self._status(req), 'APPROVED')


# --- 3, 5, 8: the diff covers what hangs off the routing, in a fixed order ------------------

class DiffCoversAttachedRecordsTests(cc.PcrRebaseTestCase):

    def _changes(self, draft):
        from Tracker.services.change_control.diff import compute_process_diff
        diff = compute_process_diff(self.baseline, draft)
        return {k for m in diff['steps']['modified'] for k in m['changes']}, diff

    def test_a_measurements_tolerance_is_in_the_diff(self):                            # 3a
        from Tracker.models import MeasurementDefinition
        MeasurementDefinition.objects.create(step=self.cleaning, label='OD', type='NUMERIC',
                                             nominal=9, upper_tol=1, lower_tol=1)
        pcr, draft = self._propose(title='Tighter OD')
        self._edit_step_on_draft(draft, self.cleaning.identity_id, description='Notes')
        fork = self._draft_step(draft, self.cleaning)
        row = MeasurementDefinition.objects.filter(step=fork, label='OD').first()
        if row is None:
            MeasurementDefinition.objects.create(step=fork, label='OD', type='NUMERIC',
                                                 nominal=10, upper_tol=1, lower_tol=1)
        else:
            MeasurementDefinition.objects.filter(pk=row.pk).update(nominal=10)
        keys, _ = self._changes(draft)
        self.assertIn('measurement:OD', keys)

    def test_a_substeps_load_seal_is_in_the_diff(self):                                # 3b
        from Tracker.models.dwi import Substep
        Substep.objects.create(step=self.cleaning, title='Load the basket', order=1)
        pcr, draft = self._propose(title='Seal on load')
        self._edit_step_on_draft(draft, self.cleaning.identity_id, description='Notes')
        Substep.objects.filter(step=self._draft_step(draft, self.cleaning)).update(seals_load=True)
        _, diff = self._changes(draft)
        changed = [m['changes'] for block in diff['substeps'].values() for m in block['modified']]
        self.assertTrue(any('seals_load' in c for c in changed), diff['substeps'])

    def test_process_training_is_in_the_diff(self):                                    # 3c
        from Tracker.models import TrainingRequirement, TrainingType
        pcr, draft = self._propose(title='Train for it')
        TrainingRequirement.objects.create(
            training_type=TrainingType.objects.create(name='Clean room'), process=draft)
        _, diff = self._changes(draft)
        self.assertIn('training:Clean room', diff['process'])

    def test_the_diff_lists_come_in_a_fixed_order(self):                               # 5
        from Tracker.models import ProcessStep, StepEdge, Steps
        pcr, draft = self._propose(title='Branches')
        steps = [Steps.objects.create(name=f'B{i}', part_type=self.part_type) for i in range(5)]
        for i, s in enumerate(steps):
            ProcessStep.objects.create(process=draft, step=s, order=10 + i)
            StepEdge.objects.create(process=draft, from_step=self._draft_step(draft, self.milling),
                                    to_step=s, edge_type='ALTERNATE')
        _, diff = self._changes(draft)
        added = [(e['from_step_identity'], e['to_step_identity']) for e in diff['edges']['added']]
        self.assertEqual(added, sorted(added))
        idents = [s['identity_id'] for s in diff['steps']['added']]
        self.assertEqual(idents, sorted(idents))

    def test_a_cancelled_drafts_step_fork_leaves_the_line(self):                       # 8
        from Tracker.services.change_control.process_change import cancel_change
        pcr, draft = self._propose(title='Abandoned')
        self._edit_step_on_draft(draft, self.cleaning.identity_id, description='Never mind')
        cancel_change(pcr, user=self.user_a, reason="Not needed")
        self.cleaning.refresh_from_db()
        self.assertEqual([s.pk for s in self.cleaning.get_version_history()], [self.cleaning.pk])


class DiffCompletenessTests(TenantTestCase):                                           # 3d

    def test_every_attached_record_is_diffed_or_left_out_on_purpose(self):
        from Tracker.models import ProcessStep, Processes, StepEdge, Steps
        from Tracker.models.dwi import Substep
        from Tracker.services.change_control import diff as d
        for model in (Processes, Steps, ProcessStep, Substep, StepEdge):
            name = model.__name__
            rels = {r.get_accessor_name() for r in model._meta.related_objects}
            listed = d._DIFFED_RELATIONS.get(name, set()) | set(d._NOT_ROUTING_RELATIONS[name])
            with self.subTest(model=name):
                self.assertEqual(rels - listed, set(),
                                 "a new record attached: diff it, or say why it isn't routing")
                self.assertEqual(listed - rels, set(), "listed but not a relation")

    def test_every_field_of_an_attached_record_is_diffed_or_left_out(self):
        from Tracker.models import (MeasurementDefinition, SamplingRule, SamplingRuleSet,
                                    StepMeasurementRequirement, StepTiming, TrainingRequirement)
        from Tracker.models.dwi import Substep, SubstepResource
        from Tracker.services.change_control import diff as d
        covered = {Substep: d._SUBSTEP_DIFF_FIELDS + ('body_blocks',),
                   MeasurementDefinition: d._MEASUREMENT_DIFF_FIELDS,
                   StepMeasurementRequirement: d._MEASUREMENT_REQ_DIFF_FIELDS,
                   StepTiming: d._TIMING_DIFF_FIELDS,
                   TrainingRequirement: d._TRAINING_DIFF_FIELDS,
                   SubstepResource: d._RESOURCE_DIFF_FIELDS,
                   SamplingRuleSet: d._SAMPLING_DIFF_FIELDS,
                   SamplingRule: d._SAMPLING_RULE_DIFF_FIELDS}
        for model, diffed in covered.items():
            fields = {f.attname for f in model._meta.concrete_fields}
            left_out = d._NOT_ROUTING[model.__name__]
            with self.subTest(model=model.__name__):
                self.assertEqual(fields - set(diffed) - left_out, set())
                self.assertEqual((set(diffed) | left_out) - fields, set())


class DraftRefreshOnAttachedRecordsTests(cc.RegulatedModeEndToEndTestCase):

    def test_a_measurement_added_to_a_draft_withdraws_the_approvals(self):              # 3
        from Tracker.models import ApprovalResponse, MeasurementDefinition, ProcessStep
        from Tracker.services.mes.steps import create_new_step_version
        pcr, ar = self._submitted_pcr()
        draft = pcr.draft_process_version
        s1 = ProcessStep.objects.filter(process=draft).exclude(step__is_terminal=True).first().step
        fork = create_new_step_version(s1, user=self.user_a, change_description='edit',
                                       process=draft)
        response = ApprovalResponse.submit_response(approval_request=ar, approver=self.approver_1,
                                                    decision='APPROVED', comments='ok')
        with self.captureOnCommitCallbacks(execute=True):
            MeasurementDefinition.objects.create(step=fork, label='Bore', type='NUMERIC', nominal=5)
        response.refresh_from_db()
        self.assertEqual(response.decision, 'WITHDRAWN')


# --- 4: process training carries to new versions --------------------------------------------

class ProcessTrainingCarriesTests(cc.PcrRebaseTestCase):

    def test_the_implemented_version_keeps_the_process_training(self):
        from Tracker.models import TrainingRequirement, TrainingType
        from Tracker.services.change_control.rebase import find_current_approved
        tt = TrainingType.objects.create(name='Injector bench')
        TrainingRequirement.objects.create(training_type=tt, process=self.baseline)
        pcr, draft = self._propose(title='Edit')
        self.assertTrue(TrainingRequirement.objects.filter(process=draft, training_type=tt).exists())
        self._edit_step_on_draft(draft, self.cleaning.identity_id, description='Edit')
        self._approve_and_implement(pcr)
        current = find_current_approved(self.baseline)
        self.assertNotEqual(current.pk, self.baseline.pk)
        self.assertEqual(list(current.training_requirements.filter(archived=False)
                              .values_list('training_type', flat=True)), [tt.pk])


# --- 6, 7: approving an empty change; separation of duties on the order -----------------------

class EmptyChangeAndSeparationTests(cc.RegulatedModeEndToEndTestCase):

    def _emptied(self):
        pcr, ar = self._submitted_pcr()
        draft = pcr.draft_process_version
        draft.name = self.baseline.name           # the rename taken back
        draft.save(update_fields=['name'])
        return pcr, ar

    def test_an_emptied_change_isnt_approved(self):                                      # 6
        from Tracker.services.change_control.process_change import (
            ChangeControlMode, NothingToApprove, approve_pcr)
        pcr, _ = self._emptied()
        with self.assertRaisesMessage(NothingToApprove, "nothing to approve"):
            approve_pcr(pcr, user=self.approver_1, mode=ChangeControlMode.REGULATED)

    def test_the_signature_that_would_approve_it_is_refused(self):                       # 6
        from django.core.exceptions import ValidationError
        from Tracker.models import ApprovalResponse
        pcr, ar = self._emptied()
        ApprovalResponse.submit_response(approval_request=ar, approver=self.approver_1,
                                         decision='APPROVED', comments='ok')
        with self.assertRaisesMessage(ValidationError, "nothing to approve"):
            ApprovalResponse.submit_response(approval_request=ar, approver=self.approver_2,
                                             decision='APPROVED', comments='ok')
        pcr.refresh_from_db()
        self.assertEqual(pcr.status, 'SUBMITTED')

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
        return pco

    def test_the_orders_author_is_kept_off_its_approval(self):                           # 7
        from Tracker.services.change_control.process_change import mark_pco_approved
        pco = self._order()
        with self.assertRaisesMessage(ValueError, "Two-person rule"):
            mark_pco_approved(pco, user=self.user_a)

    def test_the_requests_approver_may_approve_the_order(self):                          # 7
        from Tracker.services.change_control.process_change import mark_pco_approved
        pco = self._order()
        approver = pco.created_by          # the request's approval created the order
        self.assertNotEqual(approver.pk, self.user_a.pk)
        mark_pco_approved(pco, user=approver)
        pco.refresh_from_db()
        self.assertEqual(pco.status, 'APPROVED')


# --- 9: a rebuild level saves -------------------------------------------------------------------

class RebuildLevelEditTests(TenantTestCase):

    def test_editing_a_rebuild_level_versions_it_and_keeps_its_codes(self):
        from Tracker.models import PartTypes, RebuildScopePreset, RepairCode
        from Tracker.serializers.reman import RebuildScopePresetSerializer
        core_type = PartTypes.objects.create(name='Injector', ID_prefix='INJ-')
        code = RepairCode.objects.create(code='BASE', name='Base rebuild', trigger='ALWAYS')
        preset = RebuildScopePreset.objects.create(core_type=core_type, name='Standard')
        preset.codes.set([code])
        s = RebuildScopePresetSerializer(preset, data={'name': 'Standard plus'}, partial=True,
                                         context={'request': None})
        self.assertTrue(s.is_valid(), s.errors)
        updated = s.save()
        self.assertEqual(updated.name, 'Standard plus')
        self.assertEqual(list(updated.codes.values_list('code', flat=True)), ['BASE'])
