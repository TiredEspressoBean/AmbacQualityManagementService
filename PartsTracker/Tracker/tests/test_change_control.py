"""
Tests for Change Control services — PCR / PCO / PCN lifecycle.

Coverage:
  - Sequencing: format, per-tenant / per-type / per-year isolation, concurrency.
  - Impact analysis: in-flight filter, snapshot shape.
  - PCR: submit / approve / reject / cancel state machine, validation gates.
  - PCO: create-from-PCR (SIMPLIFIED + REGULATED), author, approve,
         separation-of-duties, implement (all disposition variants),
         cancel.
  - PCN: auto-create + auto-release in SIMPLIFIED, DRAFT in REGULATED,
         release with separation-of-duties, close with evidence.
  - Constraints: one open PCR per target_process (serial constraint).
"""
from __future__ import annotations

from uuid import uuid4

from Tracker.models import (
    ApprovalRequest,
    ApprovalTemplate,
    Approval_Type,
    ArtifactSequence,
    Companies,
    Orders,
    OrdersStatus,
    PartTypes,
    ProcessChangeMigrationDisposition,
    ProcessChangeNotice,
    ProcessChangeOrder,
    ProcessChangeRequest,
    Processes,
    ProcessStatus,
    ProcessStep,
    Steps,
    WorkOrder,
    WorkOrderStatus,
)
from Tracker.services.change_control import (
    ChangeControlMode,
    approve_pcr,
    approve_pco,
    author_pco,
    cancel_pco,
    cancel_pcr,
    close_pcn,
    create_pco_from_approved_pcr,
    create_pcn_from_implemented_pco,
    implement_pco,
    list_affected_workorders,
    mark_pco_approved,
    next_artifact_number,
    reject_pcr,
    release_pcn,
    snapshot_affected_workorders,
    submit_pcr,
)
from Tracker.tests.base import TenantTestCase


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_approved_process(tenant, user, part_type, *, name='Injector Assembly'):
    """Build a minimal APPROVED Process with one ProcessStep + one Step."""
    process = Processes.objects.create(
        name=name,
        part_type=part_type,
        status=ProcessStatus.APPROVED,
        approved_by=user,
    )
    step = Steps.objects.create(
        name='Final Inspection',
        part_type=part_type,
        pass_threshold=1.0,
    )
    ProcessStep.objects.create(
        process=process, step=step, order=1, is_entry_point=True,
    )
    _add_terminal(process, part_type)
    return process, step


def _add_terminal(process, part_type, order=99):
    """A routing must end at a Terminal step to be approvable (approve_process
    refuses flow errors), so fixture routings carry one after their last step."""
    done = Steps.objects.create(name='Done', part_type=part_type, is_terminal=True)
    ProcessStep.objects.create(process=process, step=done, order=order)
    return done


def _make_workorder(tenant, process, *, status=WorkOrderStatus.IN_PROGRESS, erp='WO-001'):
    """Create a minimal WorkOrder pinned to a specific process version."""
    company = Companies.objects.create(name=f'Cust-{erp}')
    order = Orders.objects.create(
        name=f'Order-{erp}',
        company=company,
        order_status=OrdersStatus.IN_PROGRESS,
    )
    return WorkOrder.objects.create(
        ERP_id=erp,
        related_order=order,
        process=process,
        workorder_status=status,
        quantity=1,
    )


def _make_pcr_template(tenant):
    # Tenant signal seeds PCR_APPROVAL via defaults_service. Reuse the
    # existing row instead of creating a duplicate (unique constraint on
    # tenant + template_name).
    tpl, _ = ApprovalTemplate.objects.get_or_create(
        tenant=tenant,
        approval_type=Approval_Type.PCR_APPROVAL,
        defaults={'template_name': 'PCR Approval'},
    )
    return tpl


def _make_pco_template(tenant):
    tpl, _ = ApprovalTemplate.objects.get_or_create(
        tenant=tenant,
        approval_type=Approval_Type.PCO_APPROVAL,
        defaults={'template_name': 'PCO Approval'},
    )
    return tpl


def _make_pcn_template(tenant):
    return ApprovalTemplate.objects.create(
        tenant=tenant,
        template_name='PCN Release',
        approval_type=Approval_Type.PCN_RELEASE,
    )


def _pcr_reviewer(tenant):
    """Someone besides the PCR's author, to approve it in REGULATED mode — the two-person
    rule (user ruling 2026-12-17) refuses an author-only approval."""
    from Tracker.models import User
    user, _ = User.objects.get_or_create(username=f'pcr-reviewer-{tenant.pk}',
                                         defaults={'tenant': tenant})
    return user


def _make_pcr(tenant, user, target_process, *, title='Tighten Step 4 tolerance'):
    return ProcessChangeRequest.objects.create(
        tenant=tenant,
        artifact_number=next_artifact_number(
            tenant_id=tenant.id, artifact_type='PCR',
        ),
        target_process=target_process,
        title=title,
        proposed_change='Reduce Step 4 tolerance from ±0.005 to ±0.003.',
        justification='Customer-requested per quality issue ticket.',
        risk_analysis='Tighter tolerance reduces yield ~2%; customer accepts.',
        created_by=user,
    )


# ---------------------------------------------------------------------------
# Sequencing
# ---------------------------------------------------------------------------

class ArtifactSequenceTestCase(TenantTestCase):
    """Sequencing service: format, isolation, monotonicity."""

    def test_format_is_type_year_seq_4(self):
        n = next_artifact_number(
            tenant_id=self.tenant_a.id, artifact_type='PCR', year=2026,
        )
        self.assertEqual(n, 'PCR-2026-0001')

    def test_increments_within_same_tenant_type_year(self):
        a = next_artifact_number(
            tenant_id=self.tenant_a.id, artifact_type='PCR', year=2026,
        )
        b = next_artifact_number(
            tenant_id=self.tenant_a.id, artifact_type='PCR', year=2026,
        )
        self.assertEqual(a, 'PCR-2026-0001')
        self.assertEqual(b, 'PCR-2026-0002')

    def test_separate_sequences_per_artifact_type(self):
        pcr = next_artifact_number(
            tenant_id=self.tenant_a.id, artifact_type='PCR', year=2026,
        )
        pco = next_artifact_number(
            tenant_id=self.tenant_a.id, artifact_type='PCO', year=2026,
        )
        pcn = next_artifact_number(
            tenant_id=self.tenant_a.id, artifact_type='PCN', year=2026,
        )
        self.assertEqual(pcr, 'PCR-2026-0001')
        self.assertEqual(pco, 'PCO-2026-0001')
        self.assertEqual(pcn, 'PCN-2026-0001')

    def test_separate_sequences_per_tenant(self):
        a = next_artifact_number(
            tenant_id=self.tenant_a.id, artifact_type='PCR', year=2026,
        )
        b = next_artifact_number(
            tenant_id=self.tenant_b.id, artifact_type='PCR', year=2026,
        )
        # Same number across tenants — correct, not a bug.
        self.assertEqual(a, 'PCR-2026-0001')
        self.assertEqual(b, 'PCR-2026-0001')

    def test_separate_sequences_per_year(self):
        a_2026 = next_artifact_number(
            tenant_id=self.tenant_a.id, artifact_type='PCR', year=2026,
        )
        a_2027 = next_artifact_number(
            tenant_id=self.tenant_a.id, artifact_type='PCR', year=2027,
        )
        self.assertEqual(a_2026, 'PCR-2026-0001')
        self.assertEqual(a_2027, 'PCR-2027-0001')

    def test_artifact_type_required(self):
        with self.assertRaises(ValueError):
            next_artifact_number(
                tenant_id=self.tenant_a.id, artifact_type='', year=2026,
            )


# ---------------------------------------------------------------------------
# Impact analysis
# ---------------------------------------------------------------------------

class ImpactAnalysisTestCase(TenantTestCase):
    """snapshot_affected_workorders / list_affected_workorders behavior."""

    def setUp(self):
        super().setUp()
        self.part_type = PartTypes.objects.create(name='PT', ID_prefix='PT-')
        self.process, _ = _make_approved_process(
            self.tenant_a, self.user_a, self.part_type,
        )

    def test_includes_in_flight_statuses(self):
        wo_pending = _make_workorder(
            self.tenant_a, self.process, status=WorkOrderStatus.PENDING, erp='P',
        )
        wo_running = _make_workorder(
            self.tenant_a, self.process, status=WorkOrderStatus.IN_PROGRESS, erp='R',
        )
        wo_hold = _make_workorder(
            self.tenant_a, self.process, status=WorkOrderStatus.ON_HOLD, erp='H',
        )

        ids = {w.id for w in list_affected_workorders(self.process)}
        self.assertEqual(ids, {wo_pending.id, wo_running.id, wo_hold.id})

    def test_excludes_completed_and_cancelled(self):
        _make_workorder(
            self.tenant_a, self.process, status=WorkOrderStatus.IN_PROGRESS, erp='R',
        )
        _make_workorder(
            self.tenant_a, self.process, status=WorkOrderStatus.COMPLETED, erp='C',
        )
        _make_workorder(
            self.tenant_a, self.process, status=WorkOrderStatus.CANCELLED, erp='X',
        )

        snapshot = snapshot_affected_workorders(self.process)
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0]['erp_id'], 'R')

    def test_snapshot_is_json_safe(self):
        _make_workorder(self.tenant_a, self.process, erp='ERP-001')
        snapshot = snapshot_affected_workorders(self.process)
        entry = snapshot[0]
        self.assertIsInstance(entry['wo_id'], str)
        self.assertEqual(entry['erp_id'], 'ERP-001')
        self.assertIn(entry['status'], WorkOrderStatus.values)


# ---------------------------------------------------------------------------
# PCR lifecycle
# ---------------------------------------------------------------------------

class PcrLifecycleTestCase(TenantTestCase):
    """ProcessChangeRequest state machine."""

    def setUp(self):
        super().setUp()
        self.part_type = PartTypes.objects.create(name='PT', ID_prefix='PT-')
        self.process, _ = _make_approved_process(
            self.tenant_a, self.user_a, self.part_type,
        )
        _make_pcr_template(self.tenant_a)
        self.pcr = _make_pcr(self.tenant_a, self.user_a, self.process)

    def test_submit_happy_path(self):
        approval_request = submit_pcr(self.pcr, user=self.user_a)
        self.pcr.refresh_from_db()

        self.assertEqual(self.pcr.status, ProcessChangeRequest.Status.SUBMITTED)
        self.assertIsNotNone(self.pcr.submitted_at)
        self.assertEqual(self.pcr.submitted_by, self.user_a)
        self.assertEqual(self.pcr.baseline_version_id, self.process.id)
        self.assertEqual(approval_request.tenant, self.tenant_a)

    def test_submit_snapshots_in_flight_workorders(self):
        wo = _make_workorder(self.tenant_a, self.process, erp='WO-1')
        submit_pcr(self.pcr, user=self.user_a)
        self.pcr.refresh_from_db()

        self.assertEqual(len(self.pcr.affected_workorders_snapshot), 1)
        self.assertEqual(
            self.pcr.affected_workorders_snapshot[0]['wo_id'],
            str(wo.id),
        )

    def test_submit_rejects_wrong_status(self):
        self.pcr.status = ProcessChangeRequest.Status.SUBMITTED
        self.pcr.save(update_fields=['status'])
        with self.assertRaises(ValueError):
            submit_pcr(self.pcr, user=self.user_a)

    def test_submit_rejects_missing_required_fields(self):
        self.pcr.justification = ''
        self.pcr.save(update_fields=['justification'])
        with self.assertRaises(ValueError) as ctx:
            submit_pcr(self.pcr, user=self.user_a)
        self.assertIn('justification', str(ctx.exception))

    def test_submit_refuses_a_draft_that_changes_nothing(self):
        """A proposed change whose draft is the approved routing unchanged would go
        through review and implementation and change nothing (Engineering walk)."""
        from Tracker.services.change_control.process_change import propose_process_change
        pcr, _draft = propose_process_change(
            self.process, user=self.user_a, title='No-op', proposed_change='Nothing',
            justification='Testing an empty change', risk_analysis='None')
        with self.assertRaises(ValueError) as ctx:
            submit_pcr(pcr, user=self.user_a)
        self.assertIn('nothing to review', str(ctx.exception))
        pcr.refresh_from_db()
        self.assertEqual(pcr.status, ProcessChangeRequest.Status.DRAFT)

    def test_a_cancelled_proposals_draft_does_not_block_the_next_change(self):
        """Cancelling a PCR archives its draft; the next change to the process must
        still be approvable (it was refused: 'A draft revision already exists')."""
        from Tracker.services.change_control.process_change import propose_process_change
        proposed, _draft = propose_process_change(self.process, user=self.user_a, title='Dropped')
        cancel_pcr(proposed, user=self.user_a, reason='Not needed')
        submit_pcr(self.pcr, user=self.user_a)
        pco = approve_pcr(self.pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        self.assertIsNotNone(pco)

    def test_submit_rejects_missing_template(self):
        ApprovalTemplate.objects.filter(
            approval_type=Approval_Type.PCR_APPROVAL,
        ).delete()
        with self.assertRaises(ValueError) as ctx:
            submit_pcr(self.pcr, user=self.user_a)
        self.assertIn('PCR_APPROVAL', str(ctx.exception))

    def test_approve_creates_pco_simplified_auto_approved(self):
        submit_pcr(self.pcr, user=self.user_a)
        pco = approve_pcr(
            self.pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED,
        )
        self.pcr.refresh_from_db()

        self.assertEqual(self.pcr.status, ProcessChangeRequest.Status.APPROVED)
        self.assertEqual(pco.status, ProcessChangeOrder.Status.APPROVED)
        self.assertIsNotNone(pco.draft_process_version)
        self.assertEqual(pco.draft_process_version.previous_version, self.process)

    def test_approve_creates_pco_regulated_draft(self):
        _make_pco_template(self.tenant_a)
        submit_pcr(self.pcr, user=self.user_a)
        pco = approve_pcr(
            self.pcr, user=_pcr_reviewer(self.tenant_a), mode=ChangeControlMode.REGULATED,
        )
        self.assertEqual(pco.status, ProcessChangeOrder.Status.DRAFT)

    def test_approve_rejects_wrong_status(self):
        with self.assertRaises(ValueError):
            approve_pcr(self.pcr, user=self.user_a)

    def test_reject_terminates_with_reason(self):
        submit_pcr(self.pcr, user=self.user_a)
        reject_pcr(self.pcr, user=self.user_a, reason='Out of scope.')
        self.pcr.refresh_from_db()

        self.assertEqual(self.pcr.status, ProcessChangeRequest.Status.REJECTED)
        self.assertEqual(self.pcr.rejected_reason, 'Out of scope.')

    def test_reject_requires_reason(self):
        submit_pcr(self.pcr, user=self.user_a)
        with self.assertRaises(ValueError):
            reject_pcr(self.pcr, user=self.user_a, reason='')

    def test_cancel_pre_approval_only(self):
        with self.assertRaisesMessage(ValueError, "Say why"):
            cancel_pcr(self.pcr, user=self.user_a)
        cancel_pcr(self.pcr, user=self.user_a, reason="No longer needed")
        self.pcr.refresh_from_db()
        self.assertEqual(self.pcr.status, ProcessChangeRequest.Status.CANCELLED)

    def test_cancel_after_approval_ends_the_whole_change(self):
        # Before implementation a change can be cancelled, approved or not — the
        # request and its order together (user ruling 2026-12-10).
        submit_pcr(self.pcr, user=self.user_a)
        pco = approve_pcr(self.pcr, user=self.user_a)
        cancel_pcr(self.pcr, user=self.user_a, reason="Customer withdrew")
        self.pcr.refresh_from_db()
        pco.refresh_from_db()
        self.assertEqual((self.pcr.status, pco.status), ('CANCELLED', 'CANCELLED'))


# ---------------------------------------------------------------------------
# Serial constraint — one open PCR per target_process
# ---------------------------------------------------------------------------

class PcrParallelOpenTestCase(TenantTestCase):
    """Multiple open PCRs against the same target_process are permitted.

    Conflicts between concurrent drafts are resolved at approval time
    by the rebase service, not by a database constraint.
    """

    def setUp(self):
        super().setUp()
        self.part_type = PartTypes.objects.create(name='PT', ID_prefix='PT-')
        self.process, _ = _make_approved_process(
            self.tenant_a, self.user_a, self.part_type,
        )
        _make_pcr_template(self.tenant_a)

    def test_second_open_pcr_allowed(self):
        first = _make_pcr(self.tenant_a, self.user_a, self.process, title='First')
        second = _make_pcr(self.tenant_a, self.user_a, self.process, title='Second')
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(first.target_process, second.target_process)

    def test_new_pcr_after_rejection_allowed(self):
        first = _make_pcr(self.tenant_a, self.user_a, self.process, title='First')
        submit_pcr(first, user=self.user_a)
        reject_pcr(first, user=self.user_a, reason='Out of scope.')

        # Rejected is terminal — new PCR against same process is fine.
        second = _make_pcr(
            self.tenant_a, self.user_a, self.process, title='Second',
        )
        self.assertEqual(second.target_process, self.process)


# ---------------------------------------------------------------------------
# Rebase + conflict detection at approval (multi-PCR)
# ---------------------------------------------------------------------------

class PcrRebaseTestCase(TenantTestCase):
    """Two PCRs against the same process. Once one ships, the other no longer applies
    to the routing as proposed: approving or implementing it is refused until its
    author brings it up to date — a fresh draft on the current routing, the earlier
    proposal kept beside it (user ruling 2026-12-09; nothing is replayed).

    The scenarios require real draft Process versions with their own Steps — built via
    `propose_process_change` so the fork chain is populated (target → draft, with
    `previous_version` linking back).
    """

    def setUp(self):
        super().setUp()
        self.part_type = PartTypes.objects.create(name='PT', ID_prefix='PT-')
        # Build a baseline APPROVED process with 2 steps so we have
        # somewhere to place disjoint edits.
        self.baseline = Processes.objects.create(
            name='Injector Reman',
            part_type=self.part_type,
            status=ProcessStatus.APPROVED,
            approved_by=self.user_a,
            is_current_version=True,
        )
        self.cleaning = Steps.objects.create(
            name='Cleaning', part_type=self.part_type,
            pass_threshold=1.0,
        )
        self.milling = Steps.objects.create(
            name='Milling', part_type=self.part_type,
            pass_threshold=1.0,
        )
        ProcessStep.objects.create(
            process=self.baseline, step=self.cleaning, order=1,
        )
        ProcessStep.objects.create(
            process=self.baseline, step=self.milling, order=2,
        )
        _add_terminal(self.baseline, self.part_type)
        _make_pcr_template(self.tenant_a)
        _make_pco_template(self.tenant_a)

    def _propose(self, *, title):
        from Tracker.services.change_control.process_change import (
            propose_process_change,
        )
        pcr, draft = propose_process_change(
            self.baseline,
            user=self.user_a,
            title=title,
            proposed_change='Edit',
            justification='Quality issue',
            risk_analysis='Low',
        )
        return pcr, draft

    def _edit_step_on_draft(self, draft, step_identity, **field_overrides):
        """Mimic an engineer's PCR-DRAFT step edit — versions the Step
        on the draft via the canonical service so the junction flips."""
        from Tracker.services.mes.steps import create_new_step_version
        ps = ProcessStep.objects.filter(
            process=draft, step__identity_id=step_identity,
        ).first()
        create_new_step_version(
            ps.step, user=self.user_a,
            change_description='Test edit',
            process=draft,
            **field_overrides,
        )

    def _approve_and_implement(self, pcr):
        """Drive a PCR all the way through implementation — only after
        `implement_pco` runs does the PCR's draft become the new
        APPROVED Process. Until then, the baseline hasn't shifted."""
        submit_pcr(pcr, user=self.user_a)
        pco = approve_pcr(pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        implement_pco(
            pco, user=self.user_b,  # SoD: implementer != approver
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.SIMPLIFIED,
        )

    def test_approval_is_refused_once_another_change_shipped(self):
        from Tracker.services.change_control.process_change import PcrOutOfDate
        pcr_a, draft_a = self._propose(title='PCR-A')
        self._edit_step_on_draft(draft_a, self.cleaning.identity_id, description='Cleaning A')
        pcr_b, draft_b = self._propose(title='PCR-B')
        self._edit_step_on_draft(draft_b, self.milling.identity_id, description='Milling B')

        self._approve_and_implement(pcr_a)
        submit_pcr(pcr_b, user=self.user_a)
        with self.assertRaisesMessage(PcrOutOfDate, "bring the change up to date"):
            approve_pcr(pcr_b, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        pcr_b.refresh_from_db()
        self.assertEqual(pcr_b.status, ProcessChangeRequest.Status.SUBMITTED)

    def test_bringing_it_up_to_date_keeps_the_old_proposal_on_a_fresh_draft(self):
        from Tracker.services.change_control.rebase import bring_pcr_up_to_date
        pcr_a, draft_a = self._propose(title='PCR-A')
        self._edit_step_on_draft(draft_a, self.cleaning.identity_id, description='Cleaning A')
        pcr_b, draft_b = self._propose(title='PCR-B')
        self._edit_step_on_draft(draft_b, self.cleaning.identity_id, description='Cleaning B')
        self._approve_and_implement(pcr_a)
        submit_pcr(pcr_b, user=self.user_a)
        pcr_b.refresh_from_db()
        proposed = pcr_b.proposed_change_diff

        bring_pcr_up_to_date(pcr_b, user=self.user_a)
        pcr_b.refresh_from_db()
        draft_b.refresh_from_db()
        current = Processes.objects.get(pk=draft_a.pk)
        self.assertEqual(pcr_b.target_process_id, current.pk)
        self.assertEqual(pcr_b.draft_process_version.previous_version_id, current.pk)
        self.assertTrue(draft_b.archived)
        self.assertEqual(pcr_b.previous_change_diff, proposed)
        self.assertEqual(pcr_b.status, ProcessChangeRequest.Status.SUBMITTED)
        # Made again on the fresh draft, it approves on the routing as it stands.
        self._edit_step_on_draft(pcr_b.draft_process_version, self.cleaning.identity_id,
                                 description='Cleaning B')
        approve_pcr(pcr_b, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        pcr_b.refresh_from_db()
        self.assertEqual(pcr_b.status, ProcessChangeRequest.Status.APPROVED)

    def _wire_baseline(self):
        """Cleaning → Milling → Done (DEFAULT), plus a Milling → Cleaning rework
        loop (ALTERNATE) that a PCR can take out and still leave a valid routing."""
        from Tracker.models import StepEdge
        done = ProcessStep.objects.get(process=self.baseline, step__is_terminal=True).step
        # The loop leads back into Cleaning, so it no longer reads as the start by
        # itself — say so, or approving a version refuses the routing.
        ProcessStep.objects.filter(process=self.baseline, step=self.cleaning).update(
            is_entry_point=True)
        for a, b, kind in ((self.cleaning, self.milling, 'DEFAULT'),
                           (self.milling, done, 'DEFAULT'),
                           (self.milling, self.cleaning, 'ALTERNATE')):
            StepEdge.objects.create(process=self.baseline, from_step=a, to_step=b,
                                    edge_type=kind)

    def _draft_step(self, draft, step):
        return ProcessStep.objects.get(process=draft, step__identity_id=step.identity_id).step

    def test_editing_a_step_leaves_its_connections_unchanged_in_the_diff(self):
        # Editing a step forks a new version and re-points the draft's edges to it.
        # The routing is the same, so the diff shows the step edit and no edges
        # (it showed every connection of the step as removed and re-added).
        from Tracker.services.change_control.diff import compute_process_diff, diff_has_changes
        self._wire_baseline()
        pcr, draft = self._propose(title='Edit only')
        self._edit_step_on_draft(draft, self.cleaning.identity_id, description='New notes')
        self.assertNotEqual(self._draft_step(draft, self.cleaning).pk, self.cleaning.pk)

        diff = compute_process_diff(self.baseline, draft)
        self.assertEqual([s['identity_id'] for s in diff['steps']['modified']],
                         [str(self.cleaning.identity_id)])
        self.assertEqual(diff['edges'], {'added': [], 'removed': []})
        self.assertTrue(diff_has_changes(diff))

    def test_a_real_rewire_is_reported_once(self):
        from Tracker.models import StepEdge
        from Tracker.services.change_control.diff import compute_process_diff, diff_has_changes
        self._wire_baseline()
        pcr, draft = self._propose(title='Rewire')
        self._edit_step_on_draft(draft, self.cleaning.identity_id, description='Also edited')
        StepEdge.objects.filter(process=draft, edge_type='ALTERNATE').delete()

        diff = compute_process_diff(self.baseline, draft)
        self.assertEqual(diff['edges']['added'], [])
        removed, = diff['edges']['removed']
        self.assertEqual((removed['from_step_name'], removed['to_step_name'],
                          removed['edge_type']), ('Milling', 'Cleaning', 'ALTERNATE'))
        self.assertEqual(removed['to_step_identity'], str(self.cleaning.identity_id))
        self.assertTrue(diff_has_changes(diff))

    def test_single_pcr_approves_with_no_rebase(self):
        # Sanity: when there's nothing to rebase against, approval is
        # the normal flow. Refresh-from-db inside approve_pcr was the
        # subtle gotcha during implementation.
        pcr, draft = self._propose(title='Single')
        draft.name = f'{draft.name} (renamed)'
        draft.save(update_fields=['name'])
        submit_pcr(pcr, user=self.user_a)
        approve_pcr(pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)

        pcr.refresh_from_db()
        self.assertEqual(pcr.status, ProcessChangeRequest.Status.APPROVED)

    def test_a_stale_approved_change_is_refused_at_implement_then_brought_up_to_date(self):
        # Both approved before either ships (approved siblings no longer block each
        # other). A ships; B's implementation would overwrite it, so it's refused. B is
        # brought up to date — back to SUBMITTED with a new approval request, its order
        # back to DRAFT — made again, re-approved, and implemented.
        from Tracker.models import ProcessChangeOrder
        from Tracker.services.change_control.process_change import PcrOutOfDate
        from Tracker.services.change_control.rebase import bring_pcr_up_to_date
        pcr_a, draft_a = self._propose(title='PCR-A')
        self._edit_step_on_draft(draft_a, self.cleaning.identity_id, description='Cleaning A')
        pcr_b, draft_b = self._propose(title='PCR-B')
        self._edit_step_on_draft(draft_b, self.cleaning.identity_id, description='Cleaning B')
        submit_pcr(pcr_a, user=self.user_a)
        pco_a = approve_pcr(pcr_a, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        submit_pcr(pcr_b, user=self.user_a)
        pco_b = approve_pcr(pcr_b, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        implement_pco(pco_a, user=self.user_b, mode=ChangeControlMode.SIMPLIFIED,
                      migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL)

        with self.assertRaises(PcrOutOfDate):
            implement_pco(pco_b, user=self.user_b, mode=ChangeControlMode.SIMPLIFIED,
                          migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL)

        bring_pcr_up_to_date(pcr_b, user=self.user_a)
        pcr_b.refresh_from_db()
        pco_b.refresh_from_db()
        self.assertEqual(pcr_b.status, ProcessChangeRequest.Status.SUBMITTED)
        self.assertEqual(pco_b.status, ProcessChangeOrder.Status.DRAFT)
        self.assertEqual(pco_b.draft_process_version_id, pcr_b.draft_process_version_id)
        self.assertTrue(ApprovalRequest.objects.filter(object_id=str(pcr_b.id),
                                                       status='PENDING').exists())

        self._edit_step_on_draft(pcr_b.draft_process_version, self.cleaning.identity_id,
                                 description='Cleaning B on A')
        pco_b = approve_pcr(pcr_b, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        implement_pco(pco_b, user=self.user_b, mode=ChangeControlMode.SIMPLIFIED,
                      migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL)
        pco_b.refresh_from_db()
        self.assertEqual(pco_b.status, ProcessChangeOrder.Status.IMPLEMENTED)

    # --- change-control hunt round 2 (batch 27): K1, K2, K8 --------------------------

    def _approved_then_brought_up(self, *, order_requests=(), pcr_requests=()):
        """A and B approved; A ships; B is brought up to date (back to SUBMITTED, its
        order to DRAFT). `order_requests`: statuses of approval requests B's order holds
        before the bring-up (the REGULATED signatures)."""
        from Tracker.models import ApprovalRequest, Approval_Type
        from django.contrib.contenttypes.models import ContentType
        from Tracker.services.change_control.rebase import bring_pcr_up_to_date
        pcr_a, draft_a = self._propose(title='PCR-A')
        self._edit_step_on_draft(draft_a, self.cleaning.identity_id, description='Cleaning A')
        pcr_b, draft_b = self._propose(title='PCR-B')
        self._edit_step_on_draft(draft_b, self.cleaning.identity_id, description='Cleaning B')
        submit_pcr(pcr_a, user=self.user_a)
        pco_a = approve_pcr(pcr_a, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        submit_pcr(pcr_b, user=self.user_a)
        pco_b = approve_pcr(pcr_b, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        for i, st in enumerate(pcr_requests):
            ApprovalRequest.objects.create(
                tenant=self.tenant_a, approval_number=f'APR-PCR-{i}', approval_type=Approval_Type.PCR_APPROVAL,
                content_type=ContentType.objects.get_for_model(type(pcr_b)), object_id=str(pcr_b.pk),
                requested_by=self.user_a, status=st)
        for i, st in enumerate(order_requests):
            ApprovalRequest.objects.create(
                tenant=self.tenant_a, approval_number=f'APR-PCO-{i}', approval_type=Approval_Type.PCO_APPROVAL,
                content_type=ContentType.objects.get_for_model(type(pco_b)), object_id=str(pco_b.pk),
                requested_by=self.user_a, status=st)
        implement_pco(pco_a, user=self.user_b, mode=ChangeControlMode.SIMPLIFIED,
                      migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL)
        bring_pcr_up_to_date(pcr_b, user=self.user_a)
        pcr_b.refresh_from_db()
        pco_b.refresh_from_db()
        return pcr_b, pco_b

    def test_k1_a_sent_back_order_cant_be_approved_or_implemented_by_itself(self):
        from Tracker.services.change_control.process_change import mark_pco_approved
        pcr_b, pco_b = self._approved_then_brought_up()
        self.assertEqual(pco_b.status, 'DRAFT')
        with self.assertRaisesMessage(ValueError, "can't go ahead until it is approved again"):
            mark_pco_approved(pco_b, user=self.user_b)
        with self.assertRaisesMessage(ValueError, "can't go ahead until it is approved again"):
            approve_pco(pco_b, user=self.user_b)

    def test_k1_regulated_its_old_approved_signatures_dont_count(self):
        from Tracker.viewsets.change_control import _latest_approval_request_for
        pcr_b, pco_b = self._approved_then_brought_up(order_requests=('APPROVED',))
        latest = _latest_approval_request_for(pco_b)
        self.assertTrue(latest is None or latest.status != 'APPROVED')

    def test_k1_regulated_a_request_pending_at_the_bring_up_is_closed(self):
        pcr_b, pco_b = self._approved_then_brought_up(order_requests=('PENDING',))
        self.assertFalse(ApprovalRequest.objects.filter(object_id=str(pco_b.pk),
                                                        status='PENDING').exists())

    def test_k1_rejecting_the_change_after_a_bring_up_cancels_its_order(self):
        from Tracker.services.change_control.process_change import reject_pcr
        pcr_b, pco_b = self._approved_then_brought_up()
        reject_pcr(pcr_b, user=self.user_b, reason='No longer needed')
        pco_b.refresh_from_db()
        self.assertEqual(pco_b.status, 'CANCELLED')

    def test_k2_a_second_bring_up_keeps_the_proposal(self):
        from Tracker.services.change_control.diff import diff_has_changes
        from Tracker.services.change_control.rebase import bring_pcr_up_to_date
        pcr_b, _pco = self._approved_then_brought_up()
        self.assertTrue(diff_has_changes(pcr_b.previous_change_diff))
        # Another change ships before B is made again; B is brought up again, unedited.
        # C forks the routing as it now stands (A shipped), not the archived baseline.
        from Tracker.services.change_control.process_change import propose_process_change
        from Tracker.services.change_control.rebase import find_current_approved
        pcr_c, draft_c = propose_process_change(
            find_current_approved(self.baseline), user=self.user_a, title='PCR-C',
            proposed_change='Edit', justification='Quality issue', risk_analysis='Low')
        self._edit_step_on_draft(draft_c, self.milling.identity_id, description='Milling C')
        self._approve_and_implement(pcr_c)
        bring_pcr_up_to_date(pcr_b, user=self.user_a)
        pcr_b.refresh_from_db()
        self.assertTrue(diff_has_changes(pcr_b.previous_change_diff))

    def test_k8_withdrawn_after_a_bring_up_the_change_is_editable(self):
        from Tracker.services.core.approval import withdraw_approval_request
        from Tracker.services.core.approval_lock import _frozen_reason
        # REGULATED: the change holds an APPROVED request from its first round.
        pcr_b, _pco = self._approved_then_brought_up(pcr_requests=('APPROVED',))
        live = ApprovalRequest.objects.get(object_id=str(pcr_b.pk), status='PENDING')
        withdraw_approval_request(live, self.user_a, 'Re-make the edit first')
        pcr_b.refresh_from_db()
        self.assertEqual(pcr_b.status, 'DRAFT')
        self.assertIsNone(_frozen_reason(pcr_b))

    def test_approved_sibling_with_disjoint_edits_does_not_block(self):
        # PCR-A and PCR-B both forked from the same baseline but edit
        # *different* steps. The approved-sibling check should be a
        # no-op since intents don't overlap — both must approve cleanly
        # to preserve the multi-PCR-per-baseline design.
        pcr_a, draft_a = self._propose(title='PCR-A')
        self._edit_step_on_draft(
            draft_a, self.cleaning.identity_id, description='Cleaning A',
        )
        pcr_b, draft_b = self._propose(title='PCR-B')
        self._edit_step_on_draft(
            draft_b, self.milling.identity_id, description='Milling B',
        )

        submit_pcr(pcr_a, user=self.user_a)
        approve_pcr(pcr_a, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)

        submit_pcr(pcr_b, user=self.user_a)
        approve_pcr(pcr_b, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)

        pcr_b.refresh_from_db()
        self.assertEqual(pcr_b.status, ProcessChangeRequest.Status.APPROVED)


# ---------------------------------------------------------------------------
# PCO lifecycle
# ---------------------------------------------------------------------------

class PcoLifecycleTestCase(TenantTestCase):
    """ProcessChangeOrder state machine and Pattern C version creation."""

    def setUp(self):
        super().setUp()
        self.part_type = PartTypes.objects.create(name='PT', ID_prefix='PT-')
        self.process, _ = _make_approved_process(
            self.tenant_a, self.user_a, self.part_type,
        )
        _make_pcr_template(self.tenant_a)
        _make_pco_template(self.tenant_a)
        self.pcr = _make_pcr(self.tenant_a, self.user_a, self.process)
        submit_pcr(self.pcr, user=self.user_a)

    def test_create_pco_creates_draft_version(self):
        pco = approve_pcr(
            self.pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED,
        )
        self.assertIsNotNone(pco.draft_process_version)
        self.assertEqual(pco.draft_process_version.status, ProcessStatus.DRAFT)
        self.assertEqual(pco.draft_process_version.previous_version, self.process)

    def test_create_pco_duplicate_rejected(self):
        approve_pcr(self.pcr, user=self.user_a)
        with self.assertRaises(ValueError):
            create_pco_from_approved_pcr(self.pcr, user=self.user_a)

    def test_author_pco_updates_fields(self):
        pco = approve_pcr(
            self.pcr, user=_pcr_reviewer(self.tenant_a), mode=ChangeControlMode.REGULATED,
        )
        from datetime import date
        author_pco(
            pco, user=self.user_a,
            implementation_plan='Custom plan.',
            effective_date=date(2026, 6, 1),
        )
        pco.refresh_from_db()
        self.assertEqual(pco.implementation_plan, 'Custom plan.')
        self.assertEqual(pco.effective_date, date(2026, 6, 1))

    def test_author_pco_rejects_non_draft(self):
        pco = approve_pcr(
            self.pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED,
        )
        # SIMPLIFIED auto-approves so PCO is APPROVED, not DRAFT
        with self.assertRaises(ValueError):
            author_pco(pco, user=self.user_a, implementation_plan='x')

    def test_approve_pco_requires_implementation_plan(self):
        pco = approve_pcr(
            self.pcr, user=_pcr_reviewer(self.tenant_a), mode=ChangeControlMode.REGULATED,
        )
        pco.implementation_plan = ''
        pco.save(update_fields=['implementation_plan'])
        with self.assertRaises(ValueError):
            approve_pco(pco, user=self.user_b)

    def test_mark_pco_approved_separation_of_duties(self):
        # The two-person rule reads the tenant's mode (REGULATED only; ruling 2026-12-16).
        from Tracker.models import Tenant
        Tenant.objects.filter(pk=self.tenant_a.pk).update(
            change_control_mode=Tenant.ChangeControlMode.REGULATED)
        pco = approve_pcr(
            self.pcr, user=_pcr_reviewer(self.tenant_a), mode=ChangeControlMode.REGULATED,
        )
        pco.tenant.refresh_from_db()
        # user_a created the PCO; their approval alone doesn't approve it.
        with self.assertRaises(ValueError) as ctx:
            mark_pco_approved(pco, user=self.user_a)
        self.assertIn('Two-person rule', str(ctx.exception))

    def test_mark_pco_approved_different_user_succeeds(self):
        pco = approve_pcr(
            self.pcr, user=_pcr_reviewer(self.tenant_a), mode=ChangeControlMode.REGULATED,
        )
        # Make user_b a member of tenant_a so they can sign in this tenant.
        self.user_b.tenant = self.tenant_a
        self.user_b.save(update_fields=['tenant'])

        mark_pco_approved(pco, user=self.user_b)
        pco.refresh_from_db()
        self.assertEqual(pco.status, ProcessChangeOrder.Status.APPROVED)
        self.assertEqual(pco.approved_by, self.user_b)

    def test_cancel_pco_pre_implementation_only(self):
        pco = approve_pcr(self.pcr, user=self.user_a)
        cancel_pco(pco, user=self.user_a, reason="Superseded by another change")
        pco.refresh_from_db()
        self.assertEqual(pco.status, ProcessChangeOrder.Status.CANCELLED)
        self.assertEqual(pco.cancel_reason, "Superseded by another change")


# ---------------------------------------------------------------------------
# implement_pco — the heavy hitter (Path A migrations + PCN creation)
# ---------------------------------------------------------------------------

class ImplementPcoTestCase(TenantTestCase):
    """PCO implementation: approve_process on DRAFT + WO migrations + PCN."""

    def setUp(self):
        super().setUp()
        self.part_type = PartTypes.objects.create(name='PT', ID_prefix='PT-')
        self.process, _ = _make_approved_process(
            self.tenant_a, self.user_a, self.part_type,
        )
        _make_pcr_template(self.tenant_a)
        _make_pco_template(self.tenant_a)
        _make_pcn_template(self.tenant_a)

        self.wo1 = _make_workorder(self.tenant_a, self.process, erp='WO-1')
        self.wo2 = _make_workorder(self.tenant_a, self.process, erp='WO-2')
        self.wo3 = _make_workorder(self.tenant_a, self.process, erp='WO-3')

        self.pcr = _make_pcr(self.tenant_a, self.user_a, self.process)
        submit_pcr(self.pcr, user=self.user_a)
        self.pco = approve_pcr(
            self.pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED,
        )
        self.draft_version = self.pco.draft_process_version

    def test_implement_migrate_all(self):
        pcn = implement_pco(
            self.pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.MIGRATE_ALL,
            migration_reason='Critical safety update.',
            mode=ChangeControlMode.SIMPLIFIED,
        )
        self.pco.refresh_from_db()

        # PCO finalized
        self.assertEqual(self.pco.status, ProcessChangeOrder.Status.IMPLEMENTED)
        self.assertEqual(
            self.pco.migration_disposition,
            ProcessChangeMigrationDisposition.MIGRATE_ALL,
        )
        self.assertEqual(len(self.pco.migrated_workorder_ids), 3)

        # All WOs migrated
        for wo in (self.wo1, self.wo2, self.wo3):
            wo.refresh_from_db()
            self.assertEqual(wo.process_id, self.draft_version.id)

        # DRAFT version flipped to APPROVED
        self.draft_version.refresh_from_db()
        self.assertEqual(self.draft_version.status, ProcessStatus.APPROVED)

        # PCN auto-released in SIMPLIFIED mode
        self.assertEqual(pcn.status, ProcessChangeNotice.Status.RELEASED)

    def test_implement_keep_all(self):
        implement_pco(
            self.pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.SIMPLIFIED,
        )
        self.pco.refresh_from_db()

        self.assertEqual(len(self.pco.migrated_workorder_ids), 0)
        for wo in (self.wo1, self.wo2, self.wo3):
            wo.refresh_from_db()
            self.assertEqual(wo.process_id, self.process.id)

    def test_implement_migrate_selected(self):
        implement_pco(
            self.pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.MIGRATE_SELECTED,
            selected_workorder_ids=[self.wo1.id, self.wo3.id],
            mode=ChangeControlMode.SIMPLIFIED,
        )
        self.pco.refresh_from_db()

        self.assertEqual(len(self.pco.migrated_workorder_ids), 2)

        self.wo1.refresh_from_db()
        self.wo2.refresh_from_db()
        self.wo3.refresh_from_db()
        self.assertEqual(self.wo1.process_id, self.draft_version.id)
        self.assertEqual(self.wo2.process_id, self.process.id)  # unchanged
        self.assertEqual(self.wo3.process_id, self.draft_version.id)

    def test_implement_migrate_selected_requires_ids(self):
        with self.assertRaises(ValueError):
            implement_pco(
                self.pco, user=self.user_a,
                migration_disposition=ProcessChangeMigrationDisposition.MIGRATE_SELECTED,
                selected_workorder_ids=None,
            )

    def test_implement_pending_disposition_rejected(self):
        with self.assertRaises(ValueError):
            implement_pco(
                self.pco, user=self.user_a,
                migration_disposition=ProcessChangeMigrationDisposition.PENDING,
            )

    def test_implement_invalid_disposition_rejected(self):
        with self.assertRaises(ValueError):
            implement_pco(
                self.pco, user=self.user_a,
                migration_disposition='NOT_A_REAL_VALUE',
            )

    def test_implement_creates_pcn(self):
        pcn = implement_pco(
            self.pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.SIMPLIFIED,
        )
        self.assertEqual(pcn.order, self.pco)
        self.assertTrue(pcn.artifact_number.startswith('PCN-'))


# ---------------------------------------------------------------------------
# PCN lifecycle
# ---------------------------------------------------------------------------

class PcnLifecycleTestCase(TenantTestCase):
    """ProcessChangeNotice release + closure."""

    def setUp(self):
        super().setUp()
        self.part_type = PartTypes.objects.create(name='PT', ID_prefix='PT-')
        self.process, _ = _make_approved_process(
            self.tenant_a, self.user_a, self.part_type,
        )
        _make_pcr_template(self.tenant_a)
        _make_pco_template(self.tenant_a)
        _make_pcn_template(self.tenant_a)

        self.pcr = _make_pcr(self.tenant_a, self.user_a, self.process)
        submit_pcr(self.pcr, user=self.user_a)

    def test_pcn_auto_released_in_simplified(self):
        pco = approve_pcr(
            self.pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED,
        )
        pcn = implement_pco(
            pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.SIMPLIFIED,
        )
        self.assertEqual(pcn.status, ProcessChangeNotice.Status.RELEASED)
        self.assertEqual(pcn.released_by, self.user_a)

    def test_pcn_draft_in_regulated(self):
        # Move user_b into tenant_a so they can act as the PCO approver.
        self.user_b.tenant = self.tenant_a
        self.user_b.save(update_fields=['tenant'])

        pco = approve_pcr(
            self.pcr, user=_pcr_reviewer(self.tenant_a), mode=ChangeControlMode.REGULATED,
        )
        mark_pco_approved(pco, user=self.user_b)
        pcn = implement_pco(
            pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.REGULATED,
        )
        self.assertEqual(pcn.status, ProcessChangeNotice.Status.DRAFT)

    def test_release_pcn_separation_of_duties(self):
        # Set up REGULATED end-to-end with PCO approver = user_b.
        self.user_b.tenant = self.tenant_a
        self.user_b.save(update_fields=['tenant'])

        pco = approve_pcr(
            self.pcr, user=_pcr_reviewer(self.tenant_a), mode=ChangeControlMode.REGULATED,
        )
        mark_pco_approved(pco, user=self.user_b)
        pcn = implement_pco(
            pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.REGULATED,
        )

        # user_b approved the PCO; cannot also release the PCN.
        with self.assertRaises(ValueError) as ctx:
            release_pcn(pcn, user=self.user_b)
        self.assertIn('Separation of duties', str(ctx.exception))

    def test_release_pcn_different_user_succeeds(self):
        self.user_b.tenant = self.tenant_a
        self.user_b.save(update_fields=['tenant'])

        pco = approve_pcr(
            self.pcr, user=_pcr_reviewer(self.tenant_a), mode=ChangeControlMode.REGULATED,
        )
        mark_pco_approved(pco, user=self.user_b)
        pcn = implement_pco(
            pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.REGULATED,
        )

        # user_a (who didn't approve the PCO) releases the PCN.
        release_pcn(pcn, user=self.user_a)
        pcn.refresh_from_db()
        self.assertEqual(pcn.status, ProcessChangeNotice.Status.RELEASED)

    def test_close_pcn_requires_evidence(self):
        pco = approve_pcr(
            self.pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED,
        )
        pcn = implement_pco(
            pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.SIMPLIFIED,
        )
        with self.assertRaises(ValueError):
            close_pcn(pcn, user=self.user_a, closure_evidence='')

    def test_close_pcn_finalizes(self):
        pco = approve_pcr(
            self.pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED,
        )
        pcn = implement_pco(
            pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.SIMPLIFIED,
        )
        close_pcn(
            pcn, user=self.user_a,
            closure_evidence='Effectiveness verified at 30-day review.',
        )
        pcn.refresh_from_db()
        self.assertEqual(pcn.status, ProcessChangeNotice.Status.CLOSED)
        self.assertIsNotNone(pcn.closed_at)
        self.assertEqual(pcn.closed_by, self.user_a)

    def test_close_pcn_rejects_non_released(self):
        pco = approve_pcr(
            self.pcr, user=_pcr_reviewer(self.tenant_a), mode=ChangeControlMode.REGULATED,
        )
        # Need user_b as approver
        self.user_b.tenant = self.tenant_a
        self.user_b.save(update_fields=['tenant'])
        mark_pco_approved(pco, user=self.user_b)
        pcn = implement_pco(
            pco, user=self.user_a,
            migration_disposition=ProcessChangeMigrationDisposition.KEEP_ALL,
            mode=ChangeControlMode.REGULATED,
        )
        # PCN is in DRAFT, not RELEASED — close should fail.
        with self.assertRaises(ValueError):
            close_pcn(pcn, user=self.user_a, closure_evidence='x')

# ---------------------------------------------------------------------------
# REGULATED mode — end-to-end multi-signature lifecycle
# ---------------------------------------------------------------------------

class RegulatedModeEndToEndTestCase(TenantTestCase):
    """Tenant-field-driven REGULATED flow, end to end.

    Unlike the service-level tests above (which pass `mode=` directly),
    this exercises the real resolution chain: the tenant's
    `change_control_mode` field → `resolve_change_control_mode` → the
    approval-signature cascade. Reproduces the deferred Phase 3 smoke
    test: a PCR requiring TWO signatures, where the PCO must NOT
    auto-approve when the second signature lands.
    """

    def setUp(self):
        super().setUp()
        from Tracker.models import Tenant, User

        Tenant.objects.filter(pk=self.tenant_a.pk).update(
            change_control_mode=Tenant.ChangeControlMode.REGULATED,
        )
        self.tenant_a.refresh_from_db()

        self.approver_1 = User.objects.create_user(
            username='reg_approver_1', email='reg1@test.com',
            password='x', tenant=self.tenant_a,
        )
        self.approver_2 = User.objects.create_user(
            username='reg_approver_2', email='reg2@test.com',
            password='x', tenant=self.tenant_a,
        )

        self.part_type = PartTypes.objects.create(name='RPT', ID_prefix='RPT-')
        self.baseline = Processes.objects.create(
            name='Regulated Proc',
            part_type=self.part_type,
            status=ProcessStatus.APPROVED,
            approved_by=self.user_a,
            is_current_version=True,
        )
        step = Steps.objects.create(name='S1', part_type=self.part_type, pass_threshold=1.0)
        ProcessStep.objects.create(process=self.baseline, step=step, order=1)
        _add_terminal(self.baseline, self.part_type)

        tpl = _make_pcr_template(self.tenant_a)
        tpl.approval_flow_type = 'ALL_REQUIRED'
        tpl.save(update_fields=['approval_flow_type'])
        tpl.default_approvers.set([self.approver_1, self.approver_2])
        _make_pco_template(self.tenant_a)

    def _submitted_pcr(self):
        from Tracker.services.change_control.process_change import propose_process_change
        pcr, draft = propose_process_change(
            self.baseline, user=self.user_a,
            title='Regulated change', proposed_change='c',
            justification='c', risk_analysis='c',
        )
        draft.name = 'Regulated Proc (renamed)'
        draft.save(update_fields=['name'])
        return pcr, submit_pcr(pcr, user=self.user_a)

    def test_two_signatures_required_pco_stays_draft(self):
        from Tracker.models import Approval_Status_Type, ApprovalResponse

        pcr, ar = self._submitted_pcr()
        self.assertEqual(ar.status, Approval_Status_Type.PENDING)

        # First signature: not enough — nothing transitions.
        ApprovalResponse.submit_response(
            approval_request=ar, approver=self.approver_1,
            decision='APPROVED', comments='LGTM (1/2)',
        )
        ar.refresh_from_db()
        pcr.refresh_from_db()
        self.assertEqual(ar.status, Approval_Status_Type.PENDING)
        self.assertEqual(pcr.status, ProcessChangeRequest.Status.SUBMITTED)

        # Second signature: AR completes, cascade fires with the
        # tenant's REGULATED mode.
        ApprovalResponse.submit_response(
            approval_request=ar, approver=self.approver_2,
            decision='APPROVED', comments='LGTM (2/2)',
        )
        ar.refresh_from_db()
        pcr.refresh_from_db()
        self.assertEqual(ar.status, Approval_Status_Type.APPROVED)
        self.assertEqual(pcr.status, ProcessChangeRequest.Status.APPROVED)

        # The load-bearing REGULATED assertion: the PCO exists but is
        # DRAFT — awaiting its own author/approve signature cycle. The
        # old cascade defaulted to SIMPLIFIED and auto-approved it.
        pco = pcr.order
        self.assertIsNotNone(pco)
        self.assertEqual(pco.status, ProcessChangeOrder.Status.DRAFT)

        # The dangling-AR cleanup must not have clobbered the
        # legitimately-APPROVED request.
        ar.refresh_from_db()
        self.assertEqual(ar.status, Approval_Status_Type.APPROVED)

    def test_simplified_single_click_cancels_pending_ar(self):
        from Tracker.models import Tenant, Approval_Status_Type, ApprovalRequest

        Tenant.objects.filter(pk=self.tenant_a.pk).update(
            change_control_mode=Tenant.ChangeControlMode.SIMPLIFIED,
        )
        self.tenant_a.refresh_from_db()

        pcr, ar = self._submitted_pcr()
        self.assertEqual(ar.status, Approval_Status_Type.PENDING)

        # SIMPLIFIED single-click: no signatures collected; the manual
        # approve path resolves the dangling AR as CANCELLED and the
        # PCO auto-approves.
        pco = approve_pcr(pcr, user=self.user_a, mode=ChangeControlMode.SIMPLIFIED)
        pcr.refresh_from_db()
        ar.refresh_from_db()

        self.assertEqual(pcr.status, ProcessChangeRequest.Status.APPROVED)
        self.assertEqual(pco.status, ProcessChangeOrder.Status.APPROVED)
        self.assertEqual(
            ar.status, Approval_Status_Type.CANCELLED,
            'Single-click approval should cancel the pending AR so it '
            'stops haunting approver inboxes.',
        )
        self.assertIsNotNone(ar.completed_at)


class ChangeControlPartialSerializationTestCase(TenantTestCase):
    """A PATCH response keeps the unset *_by_username keys (2026-10-12).

    They were declared with `default=None`. DRF skips a defaulted field on a partial
    serialisation, so a PATCH of a DRAFT PCR answered without `submitted_by_username`.
    The generated client requires the key (string | null), so it rejected the 200 and
    "Submit failed". The PCR never left DRAFT, and nothing after it was reachable.
    """

    def setUp(self):
        super().setUp()
        self.part_type = PartTypes.objects.create(name='PT', ID_prefix='PT-')
        self.process, _ = _make_approved_process(self.tenant_a, self.user_a, self.part_type)
        self.pcr = _make_pcr(self.tenant_a, self.user_a, self.process)

    def test_a_patch_response_carries_the_unset_user_fields_as_null(self):
        from rest_framework.test import APIRequestFactory
        from Tracker.serializers.change_control import ProcessChangeRequestSerializer
        request = APIRequestFactory().patch('/')
        request.user = self.user_a
        ser = ProcessChangeRequestSerializer(self.pcr, data={'title': 'Retitled'}, partial=True,
                                             context={'request': request})
        self.assertTrue(ser.is_valid(), ser.errors)
        ser.save()
        self.assertIn('submitted_by_username', ser.data)
        self.assertIsNone(ser.data['submitted_by_username'])

    def test_no_change_control_field_defaults_through_a_relation(self):
        # The general form of the trap, for the PCO and PCN serializers too.
        from rest_framework.fields import empty
        from Tracker.serializers import change_control as cc
        for ser_cls in (cc.ProcessChangeRequestSerializer, cc.ProcessChangeOrderSerializer,
                        cc.ProcessChangeNoticeSerializer):
            for name, field in ser_cls().fields.items():
                if '.' in (field.source or '') and field.default is not empty:
                    self.fail(f"{ser_cls.__name__}.{name} defaults through {field.source}; "
                              "it disappears from PATCH responses")
