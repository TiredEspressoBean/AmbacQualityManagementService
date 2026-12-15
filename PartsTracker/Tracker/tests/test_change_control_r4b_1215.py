"""Change-control round 4b — 2026-12-15 (batch 35b): a step's or process's sampling is
routing content, managed by change control. Each test failed on the code before its fix.
"""
from Tracker.tests import test_change_control as cc

_EVERY_5 = [{"rule_type": "EVERY_NTH_PART", "value": 5, "order": 1}]
_EVERY_2 = [{"rule_type": "EVERY_NTH_PART", "value": 2, "order": 1}]


def _ruleset(step=None, process=None, rules=_EVERY_5, part_type=None):
    from Tracker.models import SamplingRuleSet
    return SamplingRuleSet.create_with_rules(
        part_type=part_type or (step.part_type if step else process.part_type),
        process=process, step=step, name="Every 5th", rules=rules)


class SamplingIsRoutingTests(cc.PcrRebaseTestCase):

    def test_a_change_of_sampling_alone_is_reviewed(self):
        from Tracker.services.change_control.process_change import submit_pcr
        from Tracker.services.mes.steps import apply_step_sampling_rules_update
        _ruleset(step=self.cleaning, process=self.baseline)
        pcr, draft = self._propose(title='Sample more')
        self._edit_step_on_draft(draft, self.cleaning.identity_id)
        fork = self._draft_step(draft, self.cleaning)
        apply_step_sampling_rules_update(fork, _EVERY_2, process=draft)
        submit_pcr(pcr, user=self.user_a)          # refused as "nothing to review" before
        pcr.refresh_from_db()
        changes = {k for m in pcr.proposed_change_diff['steps']['modified'] for k in m['changes']}
        self.assertIn('sampling:all suppliers', changes)

    def test_the_steps_sampling_survives_implementation(self):
        from Tracker.models import SamplingRuleSet
        from Tracker.services.change_control.rebase import find_current_approved
        _ruleset(step=self.cleaning, process=self.baseline)
        pcr, draft = self._propose(title='Edit cleaning')
        self._edit_step_on_draft(draft, self.cleaning.identity_id, description='New notes')
        self._approve_and_implement(pcr)
        current = find_current_approved(self.baseline)
        step = self._draft_step(current, self.cleaning)
        self.assertNotEqual(step.pk, self.cleaning.pk)
        rs = SamplingRuleSet.objects.get(step=step, active=True, archived=False)
        self.assertEqual(list(rs.rules.values_list('rule_type', 'value')), [('EVERY_NTH_PART', 5)])

    def test_an_unedited_step_keeps_its_sampling_on_the_new_version(self):
        # Every ruleset is a step's (step is required) and steps are shared across
        # versions: the draft's own rows reach the same ruleset, and the diff shows none.
        from Tracker.services.change_control.diff import compute_process_diff
        from Tracker.services.qms.receiving_inspection import resolve_sampling_ruleset
        rs = _ruleset(step=self.cleaning, process=self.baseline)
        pcr, draft = self._propose(title='Anything')
        self.assertEqual(resolve_sampling_ruleset(self._draft_step(draft, self.cleaning), None), rs)
        self.assertEqual(compute_process_diff(self.baseline, draft)['steps']['modified'], [])

    def test_an_approved_steps_ruleset_isnt_edited_in_place(self):
        rs = _ruleset(step=self.cleaning, process=self.baseline)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'change_samplingruleset', 'view_samplingruleset', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        resp = self.client.patch(f"/api/Sampling-rule-sets/{rs.id}/", {"aql": "0.65"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)


class SamplingEditWithdrawsApprovalsTests(cc.RegulatedModeEndToEndTestCase):

    def test_a_ruleset_added_to_a_submitted_draft_withdraws_the_approvals(self):
        from Tracker.models import ApprovalResponse, ProcessStep
        from Tracker.services.mes.steps import create_new_step_version
        pcr, ar = self._submitted_pcr()
        draft = pcr.draft_process_version
        s1 = ProcessStep.objects.filter(process=draft).exclude(step__is_terminal=True).first().step
        fork = create_new_step_version(s1, user=self.user_a, change_description='edit', process=draft)
        response = ApprovalResponse.submit_response(approval_request=ar, approver=self.approver_1,
                                                    decision='APPROVED', comments='ok')
        with self.captureOnCommitCallbacks(execute=True):
            _ruleset(step=fork, process=draft)
        response.refresh_from_db()
        self.assertEqual(response.decision, 'WITHDRAWN')
