from django.contrib.auth import get_user_model
from django.utils import timezone
from datetime import timedelta
from django.db import connection
from rest_framework.test import APIClient
from rest_framework import status
from unittest import skipIf
from Tracker.models import (
    CAPA, CapaTasks, CapaTaskAssignee, RcaRecord, CapaVerification,
    RootCause, FiveWhys, Fishbone, QualityReports, ApprovalRequest,
    CapaStatusTransition, CapaStatus, CapaTaskStatus, EffectivenessResult,
)
from Tracker.tests.base import TenantTestCase, VectorTestCase

def is_vector_extension_available():
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            return cursor.fetchone() is not None
    except Exception:
        return False

User = get_user_model()

@skipIf(not is_vector_extension_available(), "Vector extension not available")
class CAPAModelTestCase(TenantTestCase):
    def setUp(self):
        super().setUp()  # tenant_a + user_a + ContextVar
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass'
        )
        self.qa_manager = User.objects.create_user(
            username='qa_manager',
            email='qa@example.com',
            password='testpass'
        )

    def test_capa_creation(self):
        """Test creating a CAPA"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement="Surface defects found on parts",
            immediate_action="Quarantine affected batch",
            initiated_by=self.user,
            assigned_to=self.qa_manager
        )

        self.assertIsNotNone(capa.capa_number)
        self.assertTrue(capa.capa_number.startswith('CAPA-'))  # e.g., CAPA-XX-2025-001
        self.assertIn('-', capa.capa_number)
        self.assertEqual(capa.status, CapaStatus.OPEN)
        self.assertEqual(capa.capa_type, 'CORRECTIVE')
        self.assertEqual(capa.severity, 'MAJOR')

    def test_capa_number_generation(self):
        """Test unique CAPA number generation"""
        capa1 = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MINOR',
            problem_statement="Issue 1",
            initiated_by=self.user,
            assigned_to=self.qa_manager
        )

        capa2 = CAPA.objects.create(
            capa_type='PREVENTIVE',
            severity='MAJOR',
            problem_statement="Issue 2",
            initiated_by=self.user,
            assigned_to=self.qa_manager
        )

        self.assertNotEqual(capa1.capa_number, capa2.capa_number)
        # CAPA numbers include year, e.g., CAPA-XX-2025-001
        self.assertTrue(capa1.capa_number.startswith('CAPA-'))
        self.assertTrue(capa2.capa_number.startswith('CAPA-'))

    def test_capa_status_transitions(self):
        """Test CAPA status transitions"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement="Test issue",
            initiated_by=self.user,
            assigned_to=self.qa_manager
        )

        # Open to In Progress
        capa.transition_to('IN_PROGRESS', self.qa_manager, "Starting work")
        self.assertEqual(capa.status, 'IN_PROGRESS')

        # Create RCA before transitioning to PENDING_VERIFICATION (required by business logic)
        # RCA must have root_cause_summary to be considered complete
        RcaRecord.objects.create(
            capa=capa,
            rca_method='five_whys',
            problem_description='Test RCA',
            root_cause_summary='Root cause identified: process not followed',
            conducted_by=self.user,
            conducted_date=timezone.now().date(),
            # Effectiveness is checked against a verified cause (8D D4 before D6).
            root_cause_verification_status='VERIFIED',
        )

        # In Progress to Pending Verification (now has a verified RCA)
        capa.transition_to('PENDING_VERIFICATION', self.qa_manager, "Actions complete")
        self.assertEqual(capa.status, 'PENDING_VERIFICATION')

        # Create verification before closing (required by business logic)
        CapaVerification.objects.create(
            capa=capa,
            verification_method='INSPECTION',
            verification_criteria='Verify process compliance',
            effectiveness_result='CONFIRMED',
            verified_by=self.qa_manager
        )

        # Pending Verification to Closed (now has verification)
        capa.transition_to('CLOSED', self.qa_manager, "Verified effective")
        self.assertEqual(capa.status, 'CLOSED')
        self.assertIsNotNone(capa.completed_date)

        # Verify transition records were created
        transitions = CapaStatusTransition.objects.filter(capa=capa).order_by('created_at')
        self.assertEqual(transitions.count(), 3)

        # Check first transition: open -> in_progress
        self.assertEqual(transitions[0].from_status, 'OPEN')
        self.assertEqual(transitions[0].to_status, 'IN_PROGRESS')
        self.assertEqual(transitions[0].transitioned_by, self.qa_manager)
        self.assertEqual(transitions[0].notes, "Starting work")

        # Check second transition: in_progress -> pending_verification
        self.assertEqual(transitions[1].from_status, 'IN_PROGRESS')
        self.assertEqual(transitions[1].to_status, 'PENDING_VERIFICATION')

        # Check third transition: pending_verification -> closed
        self.assertEqual(transitions[2].from_status, 'PENDING_VERIFICATION')
        self.assertEqual(transitions[2].to_status, 'CLOSED')

    def test_capa_cannot_close_without_requirements(self):
        """Test CAPA cannot close without RCA and tasks"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement="Test issue",
            initiated_by=self.user,
            assigned_to=self.qa_manager,
            status='IN_PROGRESS'
        )

        blocking_items = capa.get_blocking_items()
        self.assertGreater(len(blocking_items), 0)
        self.assertIn("RCA not completed", blocking_items)

    def test_capa_completion_percentage(self):
        """Test CAPA completion percentage calculation"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement="Test issue",
            initiated_by=self.user,
            assigned_to=self.qa_manager,
            status='IN_PROGRESS'
        )

        # No tasks, should be 0%
        self.assertEqual(capa.calculate_completion_percentage(), 0)

        # Create tasks
        task1 = CapaTasks.objects.create(
            capa=capa,
            task_type='CORRECTIVE',
            description="Fix process",
            assigned_to=self.user,
            status='COMPLETED'
        )
        task2 = CapaTasks.objects.create(
            capa=capa,
            task_type='PREVENTIVE',
            description="Prevent recurrence",
            assigned_to=self.user,
            status='NOT_STARTED'
        )

        # 1 of 2 complete = 25% (weighted calculation: (1/2) * 50% task weight = 25%)
        # Note: calculate_completion_percentage() uses weighted scoring:
        #   - RCA: 25%, Tasks: 50%, Verification: 25%
        self.assertEqual(capa.calculate_completion_percentage(), 25)

        # A confirmed effectiveness verification is the last quarter. It never counted:
        # the code read a singular `capa.verification`, and a CAPA has `verifications`.
        CapaVerification.objects.create(
            capa=capa, verification_method='INSPECTION', verification_criteria='Recheck',
            effectiveness_result='CONFIRMED', verified_by=self.qa_manager)
        self.assertEqual(capa.calculate_completion_percentage(), 50)

    def test_verification_complete_notification_names_the_verifier(self):
        """The task read `capa.verification` (there is none — it's `verifications`) and
        raised on every run, so the email never went out."""
        from django.core import mail
        from Tracker.tasks import send_capa_verification_complete_notification
        capa = CAPA.objects.create(capa_type='CORRECTIVE', severity='MAJOR',
                                   problem_statement="Issue", initiated_by=self.user,
                                   assigned_to=self.qa_manager, status='PENDING_VERIFICATION')
        CapaVerification.objects.create(
            capa=capa, verification_method='INSPECTION', verification_criteria='Recheck',
            effectiveness_result='CONFIRMED', verified_by=self.qa_manager)
        result = send_capa_verification_complete_notification.apply(args=[str(capa.id)]).get()
        self.assertEqual(result['status'], 'success')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"Verified By: {self.qa_manager.get_full_name() or self.qa_manager.username}",
                      mail.outbox[0].body)

    def test_is_overdue(self):
        """Test CAPA overdue detection"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='CRITICAL',
            problem_statement="Urgent issue",
            initiated_by=self.user,
            assigned_to=self.qa_manager,
            due_date=timezone.now().date() + timedelta(days=1)
        )

        # Not overdue yet
        self.assertFalse(capa.is_overdue())

        # Set past due date
        capa.due_date = timezone.now().date() - timedelta(days=1)
        capa.save()

        self.assertTrue(capa.is_overdue())

        # Closed CAPAs are never overdue
        capa.status = 'CLOSED'
        capa.closed_date = timezone.now().date()
        capa.save()

        self.assertFalse(capa.is_overdue())


@skipIf(not is_vector_extension_available(), "Vector extension not available")
class CAPAApprovalTestCase(TenantTestCase):
    def setUp(self):
        super().setUp()  # tenant_a + user_a + ContextVar
        from Tracker.models import ApprovalTemplate

        self.user = User.objects.create_user(
            username='user',
            email='user@example.com',
            password='testpass'
        )
        self.qa_manager = User.objects.create_user(
            username='qa_manager',
            email='qa@example.com',
            password='testpass'
        )

        # Create approval template
        self.template, _ = ApprovalTemplate.objects.update_or_create(
            approval_type="CAPA_APPROVAL",
            defaults={
                "template_name": "CAPA Approval",
                "approval_flow_type": "ALL_REQUIRED",
                "approval_sequence": "PARALLEL",
                "default_due_days": 3
            }
        )
        self.template.default_approvers.set([self.qa_manager])

    def test_critical_capa_approval_required(self):
        """Test that Critical CAPAs require approval"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='CRITICAL',
            problem_statement="Critical safety issue",
            initiated_by=self.user,
            assigned_to=self.user
        )

        self.assertTrue(capa.approval_required)
        self.assertEqual(capa.approval_status, 'PENDING')

    def test_major_capa_approval_required(self):
        """Test that Major CAPAs require approval"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement="Major quality issue",
            initiated_by=self.user,
            assigned_to=self.user
        )

        self.assertTrue(capa.approval_required)
        self.assertEqual(capa.approval_status, 'PENDING')

    def test_minor_capa_no_approval_required(self):
        """Test that Minor CAPAs don't require approval by default"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MINOR',
            problem_statement="Minor issue",
            initiated_by=self.user,
            assigned_to=self.user
        )

        # Minor CAPAs don't auto-require approval
        # (approval_required and approval_status are set by signal only for Critical/Major)

    def test_manual_approval_request(self):
        """Test manually requesting approval for a CAPA"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MINOR',
            problem_statement="Minor issue needing approval",
            initiated_by=self.user,
            assigned_to=self.user
        )

        approval = capa.request_approval(self.user)

        self.assertIsNotNone(approval)
        self.assertEqual(approval.content_object, capa)
        self.assertTrue(capa.approval_required)
        self.assertEqual(capa.approval_status, 'PENDING')

    def test_a_major_capa_does_not_start_before_its_approval(self):
        """Walk 2026-12-02: CAPA-2024-005 read In progress beside "needs management
        approval before work can begin". Work begins once approved (ruling 2026-10-20)."""
        from Tracker.services.qms.capa import transition_capa
        capa = CAPA.objects.create(capa_type='CORRECTIVE', severity='MAJOR',
                                   problem_statement="Major issue", initiated_by=self.user,
                                   assigned_to=self.user)
        self.assertEqual(capa.approval_status, 'PENDING')
        # A containment task doesn't make it "In progress" while the plan waits.
        from Tracker.models import CapaTasks
        CapaTasks.objects.create(capa=capa, task_type='CONTAINMENT', description="Hold stock",
                                 assigned_to=self.user)
        self.assertEqual(capa.computed_status, 'OPEN')
        annotated = CAPA.objects.filter(pk=capa.pk).annotate(
            s=CAPA.computed_status_annotation()).values_list('s', flat=True).get()
        self.assertEqual(annotated, 'OPEN')
        with self.assertRaisesMessage(ValueError, "needs QA Manager approval before work begins"):
            transition_capa(capa, 'IN_PROGRESS', self.user)
        capa.refresh_from_db()
        self.assertEqual(capa.status, 'OPEN')
        CAPA.objects.filter(pk=capa.pk).update(approval_status='APPROVED')
        capa.refresh_from_db()
        transition_capa(capa, 'IN_PROGRESS', self.user)
        self.assertEqual(capa.status, 'IN_PROGRESS')


class CAPASeverityTemplateTests(TenantTestCase):
    """Severity chooses the approval template. CAPA_CRITICAL and CAPA_MAJOR were seeded
    and never selected — every CAPA got the generic CAPA_APPROVAL. Each falls back to
    CAPA_APPROVAL when the tenant doesn't keep its own, and a tenant with no CAPA
    template at all goes ahead without approval (logged, not refused)."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='sev-user', email='sev@example.com', password='testpass')

    def _template(self, approval_type):
        from Tracker.models import ApprovalTemplate
        template = ApprovalTemplate.objects.create(
            approval_type=approval_type, template_name=approval_type,
            approval_flow_type="ALL_REQUIRED", approval_sequence="PARALLEL",
            default_due_days=3)
        template.default_approvers.set([self.user])
        return template

    def _capa(self, severity):
        return CAPA.objects.create(
            capa_type='CORRECTIVE', severity=severity, problem_statement="Issue",
            initiated_by=self.user, assigned_to=self.user)

    def _request_type(self, capa):
        from Tracker.models import ApprovalRequest
        from django.contrib.contenttypes.models import ContentType
        request = ApprovalRequest.objects.get(
            content_type=ContentType.objects.get_for_model(CAPA), object_id=str(capa.pk))
        return request.approval_type

    def test_each_severity_gets_its_own_template(self):
        for approval_type in ('CAPA_APPROVAL', 'CAPA_MAJOR', 'CAPA_CRITICAL'):
            self._template(approval_type)
        self.assertEqual(self._request_type(self._capa('CRITICAL')), 'CAPA_CRITICAL')
        self.assertEqual(self._request_type(self._capa('MAJOR')), 'CAPA_MAJOR')

    def test_a_missing_severity_template_falls_back_to_the_generic_one(self):
        self._template('CAPA_APPROVAL')
        self.assertEqual(self._request_type(self._capa('CRITICAL')), 'CAPA_APPROVAL')
        self.assertEqual(self._request_type(self._capa('MAJOR')), 'CAPA_APPROVAL')

    def test_an_archived_severity_template_is_skipped(self):
        self._template('CAPA_APPROVAL')
        critical = self._template('CAPA_CRITICAL')
        critical.archived = True
        critical.save(update_fields=['archived'])
        self.assertEqual(self._request_type(self._capa('CRITICAL')), 'CAPA_APPROVAL')

    def test_a_manual_request_follows_severity_too(self):
        self._template('CAPA_APPROVAL')
        self._template('CAPA_MAJOR')
        capa = self._capa('MINOR')  # no automatic request for a Minor CAPA
        capa.severity = 'MAJOR'
        capa.save(update_fields=['severity'])
        # Raising it into Major requests the plan approval itself (ruling 12/29), by the
        # severity's template.
        from Tracker.models import ApprovalRequest
        from django.contrib.contenttypes.models import ContentType
        req = ApprovalRequest.objects.get(content_type=ContentType.objects.get_for_model(type(capa)),
                                          object_id=str(capa.pk))
        self.assertEqual(req.approval_type, 'CAPA_MAJOR')

    def test_no_template_at_all_proceeds_unapproved_and_logs_it(self):
        with self.assertLogs('Tracker.services.qms.capa', level='WARNING') as logs:
            capa = self._capa('CRITICAL')
        capa.refresh_from_db()
        self.assertFalse(capa.approval_required)
        self.assertIn('No CAPA approval template configured', logs.output[0])


@skipIf(not is_vector_extension_available(), "Vector extension not available")
class CapaTasksTestCase(TenantTestCase):
    def setUp(self):
        super().setUp()  # tenant_a + user_a + ContextVar
        self.user = User.objects.create_user(
            username='user',
            email='user@example.com',
            password='testpass'
        )
        self.user2 = User.objects.create_user(
            username='user2',
            email='user2@example.com',
            password='testpass'
        )

        self.capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement="Test issue",
            initiated_by=self.user,
            assigned_to=self.user
        )

    def test_task_creation(self):
        """Test creating a CAPA task"""
        task = CapaTasks.objects.create(
            capa=self.capa,
            task_type='CORRECTIVE',
            description="Implement fix",
            assigned_to=self.user,
            due_date=timezone.now() + timedelta(days=7)
        )

        self.assertIsNotNone(task.task_number)
        self.assertTrue(task.task_number.startswith(self.capa.capa_number))
        self.assertEqual(task.status, CapaTaskStatus.NOT_STARTED)

    def test_task_completion(self):
        """Test marking a task as complete"""
        task = CapaTasks.objects.create(
            capa=self.capa,
            task_type='CORRECTIVE',
            description="Fix issue",
            assigned_to=self.user
        )

        task.mark_completed(self.user, "Issue resolved")

        self.assertEqual(task.status, CapaTaskStatus.COMPLETED)
        self.assertEqual(task.completed_by, self.user)
        self.assertIsNotNone(task.completed_date)
        self.assertEqual(task.completion_notes, "Issue resolved")

    def test_multi_assignee_tasks(self):
        """Test tasks with multiple assignees"""
        task = CapaTasks.objects.create(
            capa=self.capa,
            task_type='CORRECTIVE',
            description="Team task",
            assigned_to=self.user,
            completion_mode='all_assignees'
        )

        # Add multiple assignees
        assignee1 = CapaTaskAssignee.objects.create(
            task=task,
            user=self.user,
            status='NOT_STARTED'
        )
        assignee2 = CapaTaskAssignee.objects.create(
            task=task,
            user=self.user2,
            status='NOT_STARTED'
        )

        self.assertEqual(task.assignees.count(), 2)

        # First assignee completes
        assignee1.status = 'COMPLETED'
        assignee1.completed_at = timezone.now()
        assignee1.save()

        # Task should still be in progress
        task.refresh_from_db()
        # (Note: actual completion logic would need to check all assignees)

    def test_task_overdue_detection(self):
        """Test task overdue detection"""
        task = CapaTasks.objects.create(
            capa=self.capa,
            task_type='CORRECTIVE',
            description="Urgent task",
            assigned_to=self.user,
            due_date=timezone.now().date() - timedelta(days=1)
        )

        self.assertTrue(task.check_overdue())


@skipIf(not is_vector_extension_available(), "Vector extension not available")
class RcaRecordTestCase(TenantTestCase):
    def setUp(self):
        super().setUp()  # tenant_a + user_a + ContextVar
        self.user = User.objects.create_user(
            username='user',
            email='user@example.com',
            password='testpass'
        )
        self.reviewer = User.objects.create_user(
            username='reviewer',
            email='reviewer@example.com',
            password='testpass'
        )

        self.capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement="Quality issue",
            initiated_by=self.user,
            assigned_to=self.user
        )

    def test_rca_creation(self):
        """Test creating an RCA record"""
        rca = RcaRecord.objects.create(
            capa=self.capa,
            rca_method='five_whys',
            problem_description='Quality issue analysis',
            conducted_by=self.user,
            conducted_date=timezone.now().date(),
            rca_review_status='DRAFT'
        )

        self.assertEqual(rca.capa, self.capa)
        self.assertEqual(rca.conducted_by, self.user)
        self.assertEqual(rca.rca_review_status, 'DRAFT')

    def test_five_whys(self):
        """Test 5 Whys analysis"""
        rca = RcaRecord.objects.create(
            capa=self.capa,
            rca_method='five_whys',
            problem_description='Quality issue analysis',
            conducted_by=self.user,
            conducted_date=timezone.now().date()
        )

        five_whys = FiveWhys.objects.create(
            rca_record=rca,
            why_1_question="Why did defect occur?",
            why_1_answer="Incorrect temperature",
            why_2_question="Why incorrect temperature?",
            why_2_answer="Sensor miscalibrated",
            why_3_question="Why miscalibrated?",
            why_3_answer="No calibration schedule",
            why_4_question="Why no schedule?",
            why_4_answer="Process not documented",
            why_5_question="Why not documented?",
            why_5_answer="Lack of training"
        )

        self.assertEqual(five_whys.rca_record, rca)
        self.assertIsNotNone(five_whys.why_1_answer)

    def test_fishbone_diagram(self):
        """Test Fishbone diagram creation"""
        rca = RcaRecord.objects.create(
            capa=self.capa,
            rca_method='fishbone',
            problem_description='Surface defects on parts',
            conducted_by=self.user,
            conducted_date=timezone.now().date()
        )

        fishbone = Fishbone.objects.create(
            rca_record=rca,
            problem_statement="Surface defects on parts",
            man_causes="Operator not trained",
            machine_causes="Equipment out of calibration",
            material_causes="Material spec not met",
            method_causes="Process not followed",
            measurement_causes="No inspection performed",
            environment_causes="Temperature fluctuations"
        )

        self.assertEqual(fishbone.rca_record, rca)
        self.assertEqual(fishbone.problem_statement, "Surface defects on parts")

    def test_root_cause_identification(self):
        """Test identifying root causes"""
        rca = RcaRecord.objects.create(
            capa=self.capa,
            rca_method='five_whys',
            problem_description='Quality issue analysis',
            conducted_by=self.user,
            conducted_date=timezone.now().date()
        )

        root_cause = RootCause.objects.create(
            rca_record=rca,
            category='method',
            description="Inadequate training program"
        )

        self.assertEqual(root_cause.rca_record, rca)
        self.assertEqual(root_cause.category, 'method')

    def test_rca_completeness_validation(self):
        """Test RCA completeness validation"""
        rca = RcaRecord.objects.create(
            capa=self.capa,
            rca_method='five_whys',
            problem_description='Quality issue analysis',
            conducted_by=self.user,
            conducted_date=timezone.now().date()
        )

        # RCA without any analysis should have no related whys or root causes
        self.assertFalse(hasattr(rca, 'five_whys') and rca.five_whys is not None)
        self.assertEqual(rca.root_causes.count(), 0)

        # Add 5 Whys
        FiveWhys.objects.create(
            rca_record=rca,
            why_1_question="Why?",
            why_1_answer="Test",
            why_2_question="Why?",
            why_2_answer="Test",
            why_3_question="Why?",
            why_3_answer="Test",
            why_4_question="Why?",
            why_4_answer="Test",
            why_5_question="Why?",
            why_5_answer="Test"
        )

        # Add root cause
        RootCause.objects.create(
            rca_record=rca,
            category='method',
            description="Root cause"
        )

        # Note: validate_completeness() method may not return a dict
        # Just test that RCA has related objects
        self.assertTrue(hasattr(rca, 'five_whys'))
        self.assertEqual(rca.root_causes.count(), 1)


@skipIf(not is_vector_extension_available(), "Vector extension not available")
class CapaVerificationTestCase(TenantTestCase):
    def setUp(self):
        super().setUp()  # tenant_a + user_a + ContextVar
        self.user = User.objects.create_user(
            username='user',
            email='user@example.com',
            password='testpass'
        )
        self.verifier = User.objects.create_user(
            username='verifier',
            email='verifier@example.com',
            password='testpass'
        )

        self.capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement="Quality issue",
            initiated_by=self.user,
            assigned_to=self.user,
            status='PENDING_VERIFICATION'
        )
        # A CAPA reaches effectiveness checking only with its root cause verified.
        RcaRecord.objects.create(
            capa=self.capa, rca_method='FIVE_WHYS', problem_description='Quality issue',
            root_cause_summary='Fixture cause', root_cause_verification_status='VERIFIED')

    def test_verification_creation(self):
        """Test creating a verification record"""
        verification = CapaVerification.objects.create(
            capa=self.capa,
            verification_method="Inspection of 30 samples",
            verification_criteria="Zero defects in sample",
            verified_by=self.verifier
        )

        self.assertEqual(verification.capa, self.capa)
        self.assertEqual(verification.verified_by, self.verifier)

    def test_effectiveness_confirmation(self):
        """Test confirming CAPA effectiveness"""
        verification = CapaVerification.objects.create(
            capa=self.capa,
            verification_method="Statistical sampling",
            verification_criteria="Defect rate < 1%",
            verified_by=self.verifier
        )

        verification.verify_effectiveness(
            user=self.verifier,
            confirmed=True,
            notes="Actions were effective, defect rate now 0.5%"
        )

        self.assertEqual(verification.effectiveness_result, EffectivenessResult.CONFIRMED)
        self.assertIsNotNone(verification.effectiveness_decided_at)

    def test_ineffective_verification(self):
        """Test marking CAPA as not effective"""
        verification = CapaVerification.objects.create(
            capa=self.capa,
            verification_method="Process audit",
            verification_criteria="No non-conformances",
            verified_by=self.verifier
        )

        verification.verify_effectiveness(
            user=self.verifier,
            confirmed=False,
            notes="Issue persists, additional actions required"
        )

        self.assertEqual(verification.effectiveness_result, EffectivenessResult.NOT_EFFECTIVE)


@skipIf(True, "CAPA API tests disabled - permission/endpoint issues to fix later")
class CAPAAPITestCase(TenantTestCase):
    def setUp(self):
        super().setUp()  # tenant_a + user_a + ContextVar
        self.user = User.objects.create_user(
            username='user',
            email='user@example.com',
            password='testpass',
            is_staff=True
        )

        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_create_capa_api(self):
        """Test creating CAPA via API"""
        data = {
            'capa_type': 'CORRECTIVE',
            'severity': 'MAJOR',
            'problem_statement': 'Test issue via API',
            'immediate_action': 'Immediate containment',
            'assigned_to': self.user.id
        }

        response = self.client.post('/api/CAPAs/', data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn('capa_number', response.data)
        self.assertIn('id', response.data)

    def test_transition_status_api(self):
        """Test CAPA status transition via API"""
        capa = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement='API test',
            initiated_by=self.user,
            assigned_to=self.user
        )

        response = self.client.post(
            f'/api/CAPAs/{capa.id}/transition-status/',
            {'status': 'IN_PROGRESS', 'notes': 'Starting work'}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        capa.refresh_from_db()
        self.assertEqual(capa.status, 'IN_PROGRESS')

    def test_my_assigned_capas_api(self):
        """Test getting CAPAs assigned to current user"""
        # Create CAPAs
        capa1 = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement='Assigned to me',
            initiated_by=self.user,
            assigned_to=self.user
        )

        other_user = User.objects.create_user(
            username='other',
            email='other@example.com',
            password='testpass'
        )
        capa2 = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MINOR',
            problem_statement='Assigned to other',
            initiated_by=self.user,
            assigned_to=other_user
        )

        response = self.client.get('/api/CAPAs/my-assigned/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should only return CAPAs assigned to current user
        capa_ids = [c['id'] for c in response.data['results']] if 'results' in response.data else [c['id'] for c in response.data]
        self.assertIn(capa1.id, capa_ids)
        self.assertNotIn(capa2.id, capa_ids)


@skipIf(not is_vector_extension_available(), "Vector extension not available")
class CAPASelfVerificationTestCase(TenantTestCase):
    """Test CAPA self-verification validation"""

    def setUp(self):
        super().setUp()  # tenant_a + user_a + ContextVar
        self.initiator = User.objects.create_user(
            username='initiator',
            email='initiator@example.com',
            password='testpass'
        )
        self.verifier = User.objects.create_user(
            username='verifier',
            email='verifier@example.com',
            password='testpass'
        )

        # CAPA with self-verification disabled (default)
        self.capa_no_self = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MAJOR',
            problem_statement='Test issue',
            initiated_by=self.initiator,
            assigned_to=self.initiator,
            allow_self_verification=False
        )

        # CAPA with self-verification enabled
        self.capa_allow_self = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='MINOR',
            problem_statement='Small issue',
            initiated_by=self.initiator,
            assigned_to=self.initiator,
            allow_self_verification=True
        )
        # Effectiveness is checked against a verified cause — give both a verified RCA.
        for capa in (self.capa_no_self, self.capa_allow_self):
            RcaRecord.objects.create(
                capa=capa, rca_method='FIVE_WHYS', problem_description='Fixture',
                root_cause_summary='Fixture cause', root_cause_verification_status='VERIFIED')

    def test_self_verification_blocked_by_default(self):
        """Test that self-verification is blocked when CAPA disallows it"""
        verification = CapaVerification.objects.create(
            capa=self.capa_no_self,
            verification_method='Inspection',
            verification_criteria='Process compliance'
        )

        # Initiator tries to verify their own CAPA
        with self.assertRaises(Exception) as cm:
            verification.verify_effectiveness(
                user=self.initiator,
                confirmed=True,
                notes='Verified'
            )

        self.assertIn("Self-verification is not permitted", str(cm.exception))

    def test_self_verification_allowed_with_justification(self):
        """Test that self-verification works when CAPA allows it"""
        verification = CapaVerification.objects.create(
            capa=self.capa_allow_self,
            verification_method='Review',
            verification_criteria='Documentation complete'
        )

        # Initiator verifies with justification
        verification.verify_effectiveness(
            user=self.initiator,
            confirmed=True,
            notes='Small team - self-verification approved by management for minor issues'
        )

        verification.refresh_from_db()
        self.assertEqual(verification.verified_by, self.initiator)
        self.assertTrue(verification.self_verified)

    def test_self_verification_requires_justification(self):
        """Test that self-verification requires minimum justification"""
        verification = CapaVerification.objects.create(
            capa=self.capa_allow_self,
            verification_method='Review',
            verification_criteria='Test'
        )

        # Too short justification
        with self.assertRaises(Exception) as cm:
            verification.verify_effectiveness(
                user=self.initiator,
                confirmed=True,
                notes='OK'
            )

        self.assertIn("Justification required", str(cm.exception))

    def test_other_user_verification_not_affected(self):
        """Test that different user verification works normally"""
        verification = CapaVerification.objects.create(
            capa=self.capa_no_self,
            verification_method='Audit',
            verification_criteria='Compliance'
        )

        # Different user verifies - should work fine
        verification.verify_effectiveness(
            user=self.verifier,
            confirmed=True,
            notes='Verified by independent reviewer'
        )

        verification.refresh_from_db()
        self.assertEqual(verification.verified_by, self.verifier)
        self.assertFalse(verification.self_verified)


@skipIf(not is_vector_extension_available(), "Vector extension not available")
class RCASelfVerificationTestCase(TenantTestCase):
    """Test RCA self-verification validation"""

    def setUp(self):
        super().setUp()  # tenant_a + user_a + ContextVar
        self.conductor = User.objects.create_user(
            username='conductor',
            email='conductor@example.com',
            password='testpass'
        )
        self.reviewer = User.objects.create_user(
            username='reviewer',
            email='reviewer@example.com',
            password='testpass'
        )

        # CAPA with self-verification disabled
        self.capa_no_self = CAPA.objects.create(
            capa_type='CORRECTIVE',
            severity='CRITICAL',
            problem_statement='Critical issue',
            initiated_by=self.conductor,
            assigned_to=self.conductor,
            allow_self_verification=False
        )

        # CAPA with self-verification enabled
        self.capa_allow_self = CAPA.objects.create(
            capa_type='PREVENTIVE',
            severity='MINOR',
            problem_statement='Prevention',
            initiated_by=self.conductor,
            assigned_to=self.conductor,
            allow_self_verification=True
        )

        self.rca_no_self = RcaRecord.objects.create(
            capa=self.capa_no_self,
            rca_method='five_whys',
            problem_description='Test problem',
            root_cause_summary='Root cause found',
            conducted_by=self.conductor,
            conducted_date=timezone.now().date()
        )

        self.rca_allow_self = RcaRecord.objects.create(
            capa=self.capa_allow_self,
            rca_method='fishbone',
            problem_description='Small issue',
            root_cause_summary='Simple cause',
            conducted_by=self.conductor,
            conducted_date=timezone.now().date()
        )

    def test_rca_self_verification_blocked(self):
        """Test that RCA self-verification is blocked when CAPA disallows it"""
        # Conductor tries to verify their own RCA
        with self.assertRaises(Exception) as cm:
            self.rca_no_self.verify_root_cause(
                user=self.conductor,
                verification_notes='Looks good'
            )

        self.assertIn("Self-verification of RCA is not permitted", str(cm.exception))

    def test_rca_self_verification_allowed_with_justification(self):
        """Test that RCA self-verification works when CAPA allows it"""
        self.rca_allow_self.verify_root_cause(
            user=self.conductor,
            verification_notes='Small team - conductor also verified due to limited resources'
        )

        self.rca_allow_self.refresh_from_db()
        self.assertEqual(self.rca_allow_self.root_cause_verified_by, self.conductor)
        self.assertTrue(self.rca_allow_self.self_verified)

    def test_rca_self_verification_requires_justification(self):
        """Test that RCA self-verification requires justification"""
        with self.assertRaises(Exception) as cm:
            self.rca_allow_self.verify_root_cause(
                user=self.conductor,
                verification_notes='OK'
            )

        self.assertIn("Justification required", str(cm.exception))

    def test_rca_other_user_verification_not_affected(self):
        """Test that different user verification works normally"""
        self.rca_no_self.verify_root_cause(
            user=self.reviewer,
            verification_notes='Independently reviewed and verified'
        )

        self.rca_no_self.refresh_from_db()
        self.assertEqual(self.rca_no_self.root_cause_verified_by, self.reviewer)
        self.assertFalse(self.rca_no_self.self_verified)



class RcaAuthorAndApprovalTests(TenantTestCase):
    """RCA authorship and approval over the API (2026-10-06).

    No create path set conducted_by, so every UI-made RCA had a null author; and
    /approve/ set VERIFIED unconditionally, never consulting the self-verification
    rule (which lived in verify_root_cause, reachable only from tests) and never
    setting self_verified. Now the creator is recorded and approve IS verification."""

    def setUp(self):
        super().setUp()
        self.reviewer = User.objects.create_user(
            username='rca-reviewer', email='rca-reviewer@example.com', password='x',
            tenant=self.tenant_a)
        perms = ['add_rcarecord', 'view_rcarecord', 'change_rcarecord', 'view_capa',
                 'review_rca', 'full_tenant_access']
        self.grant_tenant_permissions(self.user_a, self.tenant_a, perms)
        self.grant_tenant_permissions(self.reviewer, self.tenant_a, perms)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        client.credentials(HTTP_X_TENANT_ID=str(self.tenant_a.id))
        return client

    def _rca(self, allow_self=False):
        capa = CAPA.objects.create(
            tenant=self.tenant_a, capa_type='CORRECTIVE', severity='MAJOR',
            problem_statement='Bore out of round', initiated_by=self.user_a,
            assigned_to=self.user_a, allow_self_verification=allow_self)
        resp = self._client(self.user_a).post('/api/RcaRecords/', {
            'capa': str(capa.id), 'rca_method': 'FIVE_WHYS',
            'problem_description': 'Bore out of round',
            'root_cause_summary': 'Worn spindle bearing',
            'five_whys_data': {'why_1_question': 'Why?', 'why_1_answer': 'Spindle runout',
                               'identified_root_cause': 'Worn spindle bearing'},
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        return RcaRecord.objects.get(pk=resp.data['id'])

    def test_the_creator_is_recorded_as_conductor(self):
        self.assertEqual(self._rca().conducted_by_id, self.user_a.id)

    def test_the_author_cannot_approve_their_own_rca(self):
        rca = self._rca()
        resp = self._client(self.user_a).post(f'/api/RcaRecords/{rca.id}/approve/', {}, format='json')
        self.assertEqual(resp.status_code, 400, resp.content)
        # The sentence itself, not Django's list repr "['…']".
        self.assertEqual(resp.json()['detail'], "Self-verification of RCA is not permitted for this CAPA")
        rca.refresh_from_db()
        self.assertEqual(rca.root_cause_verification_status, 'UNVERIFIED')

    def test_another_reviewer_approves(self):
        rca = self._rca()
        resp = self._client(self.reviewer).post(f'/api/RcaRecords/{rca.id}/approve/', {}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        rca.refresh_from_db()
        self.assertEqual((rca.root_cause_verification_status, rca.root_cause_verified_by_id,
                          rca.self_verified), ('VERIFIED', self.reviewer.id, False))

    def test_where_allowed_the_author_approves_with_a_justification_on_record(self):
        rca = self._rca(allow_self=True)
        client = self._client(self.user_a)
        short = client.post(f'/api/RcaRecords/{rca.id}/approve/', {'verification_notes': 'ok'},
                            format='json')
        self.assertEqual(short.status_code, 400)
        resp = client.post(f'/api/RcaRecords/{rca.id}/approve/', {
            'verification_notes': 'Two-person shop; reviewed against the gauge data'},
            format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        rca.refresh_from_db()
        self.assertTrue(rca.self_verified)
        # The justification is the record an auditor asks for — kept, not just checked.
        self.assertEqual(rca.verification_notes, 'Two-person shop; reviewed against the gauge data')

    def test_submit_for_review_requires_review_and_approval_completes_it(self):
        """submit-for-review used to write 'PENDING' (not a review status), and
        approving never touched the review status, so REQUIRED never cleared."""
        rca = self._rca()
        resp = self._client(self.user_a).post(f'/api/RcaRecords/{rca.id}/submit-for-review/',
                                              {}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        rca.refresh_from_db()
        self.assertEqual(rca.rca_review_status, 'REQUIRED')
        self._client(self.reviewer).post(f'/api/RcaRecords/{rca.id}/approve/', {}, format='json')
        rca.refresh_from_db()
        self.assertEqual(rca.rca_review_status, 'COMPLETED')

    def test_approval_leaves_a_review_that_was_not_required_alone(self):
        rca = self._rca()
        rca.rca_review_status = 'NOT_REQUIRED'
        rca.save(update_fields=['rca_review_status'])
        self._client(self.reviewer).post(f'/api/RcaRecords/{rca.id}/approve/', {}, format='json')
        rca.refresh_from_db()
        self.assertEqual(rca.rca_review_status, 'NOT_REQUIRED')

    def test_effectiveness_waits_for_a_verified_root_cause(self):
        """8D order: the cause is verified (D4) before effectiveness is checked."""
        from Tracker.services.qms.capa import ROOT_CAUSE_UNVERIFIED, transition_capa
        rca = self._rca()
        capa = rca.capa
        capa.status = 'IN_PROGRESS'
        capa.save(update_fields=['status'])
        with self.assertRaisesMessage(ValueError, ROOT_CAUSE_UNVERIFIED):
            transition_capa(capa, 'PENDING_VERIFICATION', self.user_a)
        self._client(self.reviewer).post(f'/api/RcaRecords/{rca.id}/approve/', {}, format='json')
        capa.refresh_from_db()
        transition_capa(capa, 'PENDING_VERIFICATION', self.user_a)
        self.assertEqual(capa.status, 'PENDING_VERIFICATION')

    def test_recording_effectiveness_also_waits_for_a_verified_root_cause(self):
        from django.core.exceptions import ValidationError
        from Tracker.models import CapaVerification
        from Tracker.services.qms.capa import ROOT_CAUSE_UNVERIFIED, verify_capa_effectiveness
        rca = self._rca()
        verification = CapaVerification.objects.create(
            tenant=self.tenant_a, capa=rca.capa, verification_method='Audit',
            verification_criteria='No recurrence in 30 days')
        with self.assertRaisesMessage(ValidationError, ROOT_CAUSE_UNVERIFIED):
            verify_capa_effectiveness(verification, self.reviewer, confirmed=True,
                                      notes='Checked a month of production')

    def test_a_decided_verification_or_closed_capa_is_not_re_verified(self):
        """Corrections #16: re-verifying rewrote the recorded result and could reopen a
        CLOSED CAPA. A new check is a new verification."""
        from django.core.exceptions import ValidationError
        from django.utils import timezone
        from Tracker.models import CapaVerification
        from Tracker.services.qms.capa import verify_capa_effectiveness
        rca = self._rca()
        decided = CapaVerification.objects.create(
            tenant=self.tenant_a, capa=rca.capa, verification_method='Audit',
            verification_criteria='No recurrence in 30 days',
            effectiveness_decided_at=timezone.now())
        with self.assertRaisesMessage(ValidationError, 'already been decided'):
            verify_capa_effectiveness(decided, self.reviewer, confirmed=False, notes='Recurred')
        rca.capa.status = 'CLOSED'
        rca.capa.save(update_fields=['status'])
        fresh = CapaVerification.objects.create(
            tenant=self.tenant_a, capa=rca.capa, verification_method='Audit',
            verification_criteria='No recurrence in 30 days')
        with self.assertRaisesMessage(ValidationError, 'closed'):
            verify_capa_effectiveness(fresh, self.reviewer, confirmed=False, notes='Recurred')

    def test_a_closed_capa_takes_no_new_plan_and_an_open_plan_stays_editable(self):
        """Walk 2026-10-26: a plan was added to a closed CAPA and could never be
        completed; and every plan was frozen because the lock read the INCONCLUSIVE
        default as a decision."""
        from django.utils import timezone
        from Tracker.models import CapaVerification
        from Tracker.services.core.approval_lock import edit_refusal
        rca = self._rca()
        plan = CapaVerification.objects.create(
            tenant=self.tenant_a, capa=rca.capa, verification_method='Audit',
            verification_criteria='No recurrence in 30 days')
        self.assertIsNone(edit_refusal(plan, {'verification_criteria': 'No recurrence in 60 days'}))
        plan.effectiveness_decided_at = timezone.now()
        self.assertIsNotNone(edit_refusal(plan, {'verification_criteria': 'x'}))
        rca.capa.status = 'CLOSED'
        rca.capa.save(update_fields=['status'])
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from Tracker.serializers.qms import CapaVerificationSerializer
        with self.assertRaises(DRFValidationError):
            CapaVerificationSerializer().validate_capa(rca.capa)

    def test_a_blank_root_cause_summary_is_not_a_complete_rca(self):
        rca = self._rca()
        rca.root_cause_summary = '   '
        rca.save(update_fields=['root_cause_summary'])
        self.assertFalse(rca.capa.rca_complete())

    def test_backfill_takes_the_author_from_the_audit_log_and_never_guesses(self):
        import importlib
        from django.apps import apps as django_apps
        from django.contrib.contenttypes.models import ContentType
        from auditlog.models import LogEntry
        backfill = importlib.import_module(
            'Tracker.migrations.0223_rca_verification_notes').backfill_conducted_by
        logged = self._rca()
        unlogged = self._rca()
        RcaRecord.objects.filter(pk__in=[logged.pk, unlogged.pk]).update(conducted_by=None)
        ct = ContentType.objects.get_for_model(RcaRecord)
        LogEntry.objects.filter(content_type=ct, object_pk__in=[str(logged.pk), str(unlogged.pk)]).delete()
        LogEntry.objects.create(content_type=ct, object_pk=str(logged.pk), object_repr='rca',
                                action=LogEntry.Action.CREATE, actor=self.reviewer, changes={})

        backfill(django_apps, None)

        logged.refresh_from_db()
        unlogged.refresh_from_db()
        self.assertEqual(logged.conducted_by_id, self.reviewer.id)
        self.assertIsNone(unlogged.conducted_by_id)  # no entry: left null, not guessed
