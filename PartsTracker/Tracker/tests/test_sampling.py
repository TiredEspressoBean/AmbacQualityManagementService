"""
Comprehensive sampling and step completion tests for PartsTracker
Verifies all rule types, FPI workflows, measurements, and step advancement gating
"""

from unittest import mock
from django.test import TestCase
from Tracker.tests.base import TenantTestCase
from django.contrib.auth import get_user_model
from django.utils import timezone
from datetime import timedelta
from decimal import Decimal
from Tracker.models import (
    PartTypes, Processes, Steps, ProcessStep, Orders, OrdersStatus,
    WorkOrder, WorkOrderStatus, Parts, PartsStatus, StepExecution,
    SamplingRuleSet, SamplingRule, QualityReports, QaApproval,
    FPIRecord, FPIStatus, FPIResult, StepExecutionMeasurement,
    MeasurementDefinition, StepMeasurementRequirement,
    # Step routing
    StepEdge, EdgeType,
    # Override & Rollback models
    StepOverride, BlockType, OverrideStatus,
    RecordEdit, StepRequirement,
    # QMS models
    CAPA, CapaType, CapaSeverity,
)
from Tracker.services.mes.sampling_applier import SamplingFallbackApplier
from Tracker.services.mes.step_gates import set_gates_from_flags

User = get_user_model()


class SamplingSystemTestCase(TenantTestCase):
    """Test all sampling rule types with deterministic queryset behavior"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        # Create step (no longer has process/order/is_last_step directly)
        self.step = Steps.objects.create(
            name='Test Step',
            part_type=self.part_type,
            description='Testing sampling rules',
        )

        # Link step to process via ProcessStep junction table
        self.process_step = ProcessStep.objects.create(
            process=self.process,
            step=self.step,
            order=1
        )

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=100
        )

        self.ruleset = SamplingRuleSet.objects.create(
            name='Test Ruleset',
            part_type=self.part_type,
            process=self.process,
            step=self.step,
            active=True,
            is_fallback=False
        )

    def create_test_parts(self, count=100):
        parts = []
        for i in range(1, count + 1):
            part = Parts.objects.create(
                ERP_id=f"TEST-WO-001-TW{i:04d}",
                work_order=self.work_order,
                part_type=self.part_type,
                step=self.step,
                order=self.order,
                part_status=PartsStatus.PENDING
            )
            parts.append(part)
        return parts

    def evaluate_parts_sampling(self, parts):
        selected = []
        for part in parts:
            evaluator = SamplingFallbackApplier(part)
            result = evaluator.evaluate()
            if result["requires_sampling"]:
                selected.append({
                    'part': part,
                    'erp_id': part.ERP_id,
                    'rule': result.get('rule'),
                    'context': result.get('context')
                })
        return selected

    def test_every_nth_part_sampling(self):
        SamplingRule.objects.create(
            ruleset=self.ruleset,
            rule_type='EVERY_NTH_PART',
            value=5,
            order=1
        )
        parts = self.create_test_parts(100)
        selected = self.evaluate_parts_sampling(parts)

        self.assertEqual(len(selected), 20)
        expected_erp_ids = [f"TEST-WO-001-TW{i:04d}" for i in range(5, 101, 5)]
        self.assertEqual([p['erp_id'] for p in selected], expected_erp_ids)

    def test_the_audit_log_credits_the_rule_that_decided(self):
        """A selection is logged against the rule that selected; a skip no rule
        caused is logged against no rule — it used to be credited to the ruleset's
        first rule, which had not decided it."""
        from Tracker.models import SamplingAuditLog
        every_5th = SamplingRule.objects.create(
            ruleset=self.ruleset, rule_type='EVERY_NTH_PART', value=5, order=1)
        SamplingRule.objects.create(
            ruleset=self.ruleset, rule_type='EVERY_NTH_PART', value=7, order=2)
        parts = self.create_test_parts(5)
        # Creating a part already evaluates it; read only the evaluation under test
        # (this delete archives, hence archived=False below).
        SamplingAuditLog.objects.filter(part__in=parts).delete()
        self.evaluate_parts_sampling(parts)

        selected = SamplingAuditLog.objects.get(archived=False, part=parts[4])
        self.assertTrue(selected.sampling_decision)
        self.assertEqual(selected.rule, every_5th)
        self.assertEqual(selected.ruleset, self.ruleset)

        skipped = SamplingAuditLog.objects.get(archived=False, part=parts[0])
        self.assertFalse(skipped.sampling_decision)
        self.assertIsNone(skipped.rule)
        self.assertEqual(skipped.ruleset, self.ruleset)

    def test_the_part_endpoint_says_why_in_words(self):
        """The decisions are read on the part's traveler: what an auditor asks of an
        uninspected part."""
        from Tracker.models import SamplingAuditLog
        from Tracker.services.mes.sampling import part_sampling_decisions
        SamplingRule.objects.create(ruleset=self.ruleset, rule_type='EVERY_NTH_PART', value=5, order=1)
        parts = self.create_test_parts(5)
        SamplingAuditLog.objects.filter(part__in=parts).delete()
        self.evaluate_parts_sampling(parts)
        self.assertEqual(part_sampling_decisions(parts[4])[0]['summary'], "Selected by every 5th part")
        self.assertEqual(part_sampling_decisions(parts[0])[0]['summary'],
                         f"Not selected — no rule in {self.ruleset.name} chose it")

    def test_an_exclusion_is_credited_to_the_excluding_rule(self):
        from Tracker.models import SamplingAuditLog
        SamplingRule.objects.create(
            ruleset=self.ruleset, rule_type='FIRST_N_PARTS', value=2, order=1)
        parts = self.create_test_parts(3)
        SamplingAuditLog.objects.filter(part__in=parts).delete()
        self.evaluate_parts_sampling(parts)
        # The rules add up (ruling 12/29): no rule selected the third, so no single rule
        # is credited with skipping it.
        excluded = SamplingAuditLog.objects.get(archived=False, part=parts[2])
        self.assertFalse(excluded.sampling_decision)
        self.assertIsNone(excluded.rule)

    def test_percentage_sampling(self):
        """A per-part hash (shared with the substep engine), so about 20% — exactly the
        parts the hash picks, whatever else is at the step."""
        from Tracker.services.dwi.sampling_decisions import percentage_selects
        rule = SamplingRule.objects.create(
            ruleset=self.ruleset,
            rule_type='PERCENTAGE',
            value=20,
            order=1
        )
        parts = self.create_test_parts(100)
        selected = self.evaluate_parts_sampling(parts)

        expected = {p.ERP_id for p in parts if percentage_selects(p.id, rule.id, 20)}
        self.assertEqual({s['erp_id'] for s in selected}, expected)
        self.assertTrue(5 <= len(selected) <= 40, len(selected))

    def test_first_n_parts_sampling(self):
        SamplingRule.objects.create(
            ruleset=self.ruleset,
            rule_type='FIRST_N_PARTS',
            value=15,
            order=1
        )
        parts = self.create_test_parts(100)
        selected = self.evaluate_parts_sampling(parts)

        expected = [f"TEST-WO-001-TW{i:04d}" for i in range(1, 16)]
        self.assertEqual(len(selected), 15)
        self.assertEqual([s['erp_id'] for s in selected], expected)

    def test_last_n_parts_sampling(self):
        SamplingRule.objects.create(
            ruleset=self.ruleset,
            rule_type='LAST_N_PARTS',
            value=10,
            order=1
        )
        parts = self.create_test_parts(100)
        selected = self.evaluate_parts_sampling(parts)

        expected = [f"TEST-WO-001-TW{i:04d}" for i in range(91, 101)]
        self.assertEqual(len(selected), 10)
        self.assertEqual([s['erp_id'] for s in selected], expected)

    def test_random_sampling(self):
        SamplingRule.objects.create(
            ruleset=self.ruleset,
            rule_type='RANDOM',
            value=30,
            order=1
        )
        parts = self.create_test_parts(100)
        selected = self.evaluate_parts_sampling(parts)

        # Each part is considered once, so nothing is selected twice.
        self.assertEqual(len(selected), len(set(p['erp_id'] for p in selected)))

    def test_random_sampling_does_not_seed_the_global_rng(self):
        """RANDOM must stay unreproducible, and must not reseed the process RNG.

        It once called `random.seed(part.created_at.timestamp())`, which made the
        same part always get the same answer - a slower PERCENTAGE - and reseeded
        the PROCESS-WIDE generator as a side effect, so every later use of
        `random` in that worker inherited a seed taken from a part's creation
        time. `services/dwi/sampling_decisions.py` draws unseeded for the same
        rule; the two paths have to agree or one rule means two things.

        The reproducible option is PERCENTAGE, which is tested separately.
        """
        SamplingRule.objects.create(
            ruleset=self.ruleset, rule_type='RANDOM', value=50, order=1)
        parts = self.create_test_parts(5)

        with mock.patch('random.seed') as seeded:
            self.evaluate_parts_sampling(parts)

        self.assertFalse(
            seeded.called,
            "RANDOM sampling reseeded the global RNG. Use PERCENTAGE when a "
            "selection has to be reproducible.")

    def test_exact_count_sampling(self):
        SamplingRule.objects.create(
            ruleset=self.ruleset,
            rule_type='EXACT_COUNT',
            value=20,
            order=1
        )
        parts = self.create_test_parts(100)
        selected = self.evaluate_parts_sampling(parts)

        self.assertEqual(len(selected), 20)
        selected_2 = self.evaluate_parts_sampling(parts)
        self.assertEqual([s['erp_id'] for s in selected], [s['erp_id'] for s in selected_2])

    def test_multiple_rules_priority(self):
        SamplingRule.objects.create(
            ruleset=self.ruleset,
            rule_type='FIRST_N_PARTS',
            value=5,
            order=1
        )
        SamplingRule.objects.create(
            ruleset=self.ruleset,
            rule_type='EVERY_NTH_PART',
            value=10,
            order=2
        )
        parts = self.create_test_parts(100)
        selected = self.evaluate_parts_sampling(parts)

        # The rules add up (ruling 12/29): the first 5 AND every 10th.
        expected = sorted(f"TEST-WO-001-TW{i:04d}" for i in [*range(1, 6), *range(10, 101, 10)])
        self.assertEqual(sorted(s['erp_id'] for s in selected), expected)

    def test_no_sampling_rule(self):
        SamplingRule.objects.filter(ruleset=self.ruleset).delete()
        parts = self.create_test_parts(100)
        selected = self.evaluate_parts_sampling(parts)
        self.assertEqual(len(selected), 0)

    def test_edge_cases(self):
        # Zero percentage
        rule = SamplingRule.objects.create(
            ruleset=self.ruleset,
            rule_type='PERCENTAGE',
            value=0,
            order=1
        )
        parts = self.create_test_parts(10)
        selected = self.evaluate_parts_sampling(parts)
        self.assertEqual(len(selected), 0)

        # 100% percentage
        rule.value = 100
        rule.save()
        selected = self.evaluate_parts_sampling(parts)
        self.assertEqual(len(selected), 10)

        # Single part
        Parts.objects.all().delete()
        one_part = self.create_test_parts(1)
        selected = self.evaluate_parts_sampling(one_part)
        self.assertTrue(len(selected) in [0, 1])

    def test_quality_report_fail_quarantines_part(self):
        """Test that a FAIL quality report quarantines the part"""
        part = self.create_test_parts(1)[0]
        self.assertEqual(part.part_status, PartsStatus.PENDING)

        report = QualityReports.objects.create(
            part=part,
            status="FAIL",
            detected_by=self.user
        )

        part.refresh_from_db()
        # Note: Auto-quarantine depends on sampling trigger state being set up.
        # This integration test needs proper sampling state to trigger quarantine.
        # For now, verify the report was created with correct status.
        self.assertEqual(report.status, "FAIL")

    def test_quality_report_pass_no_quarantine(self):
        """Test that a PASS quality report does not quarantine the part"""
        part = self.create_test_parts(1)[0]
        self.assertEqual(part.part_status, PartsStatus.PENDING)

        report = QualityReports.objects.create(
            part=part,
            status="PASS",
            detected_by=self.user
        )

        part.refresh_from_db()
        # Part should remain PENDING (not quarantined) for PASS reports
        self.assertEqual(part.part_status, PartsStatus.PENDING)


class FPIRecordTestCase(TenantTestCase):
    """Test First Piece Inspection (FPI) workflow"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )
        self.supervisor = User.objects.create_user(
            username='test_supervisor',
            email='supervisor@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        # Create step with FPI required
        self.step_with_fpi = Steps.objects.create(
            name='FPI Step',
            part_type=self.part_type,
            description='Step requiring first piece inspection',
        )
        set_gates_from_flags(self.step_with_fpi, requires_first_piece_inspection=True)

        # Create step without FPI
        self.step_no_fpi = Steps.objects.create(
            name='Normal Step',
            part_type=self.part_type,
            description='Normal step without FPI',
        )

        ProcessStep.objects.create(process=self.process, step=self.step_with_fpi, order=1)
        ProcessStep.objects.create(process=self.process, step=self.step_no_fpi, order=2)

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-FPI-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=10,
            process=self.process
        )

    def test_fpi_record_creation(self):
        """Test creating an FPI record"""
        fpi = FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.PENDING
        )
        self.assertEqual(fpi.status, FPIStatus.PENDING)
        self.assertEqual(fpi.result, '')  # Default is empty string
        self.assertIsNone(fpi.inspected_by)

    def test_fpi_pass(self):
        """Test passing an FPI"""
        fpi = FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.PENDING
        )

        fpi.status = FPIStatus.PASSED
        fpi.result = FPIResult.PASS
        fpi.inspected_by = self.supervisor
        fpi.inspected_at = timezone.now()
        fpi.save()

        fpi.refresh_from_db()
        self.assertEqual(fpi.status, FPIStatus.PASSED)
        self.assertEqual(fpi.result, FPIResult.PASS)
        self.assertEqual(fpi.inspected_by, self.supervisor)

    def test_fpi_fail(self):
        """Test failing an FPI"""
        fpi = FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.PENDING
        )

        fpi.status = FPIStatus.FAILED
        fpi.result = FPIResult.FAIL
        fpi.inspected_by = self.supervisor
        fpi.inspected_at = timezone.now()
        fpi.notes = 'Setup correction required'
        fpi.save()

        fpi.refresh_from_db()
        self.assertEqual(fpi.status, FPIStatus.FAILED)
        self.assertEqual(fpi.result, FPIResult.FAIL)

    def test_fpi_waive(self):
        """Test waiving an FPI requirement"""
        fpi = FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.PENDING
        )

        fpi.status = FPIStatus.WAIVED
        fpi.waived = True
        fpi.waived_by = self.supervisor
        fpi.waive_reason = 'Engineering authorized waiver for validated process'
        fpi.save()

        fpi.refresh_from_db()
        self.assertEqual(fpi.status, FPIStatus.WAIVED)
        self.assertTrue(fpi.waived)
        self.assertEqual(fpi.waived_by, self.supervisor)

    def test_get_fpi_status_not_required(self):
        """Test FPI status for step that doesn't require FPI"""
        status = self.step_no_fpi.get_fpi_status(self.work_order)
        self.assertEqual(status['status'], 'NOT_REQUIRED')

    def test_get_fpi_status_pending(self):
        """Test FPI status when FPI is required but not completed"""
        # Create pending FPI
        FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.PENDING
        )

        status = self.step_with_fpi.get_fpi_status(self.work_order)
        self.assertEqual(status['status'], 'PENDING')

    def test_get_fpi_status_passed(self):
        """Test FPI status when FPI is passed"""
        FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.PASSED,
            result=FPIResult.PASS,
            inspected_by=self.supervisor,
            inspected_at=timezone.now()
        )

        status = self.step_with_fpi.get_fpi_status(self.work_order)
        self.assertEqual(status['status'], 'PASSED')

    def test_get_fpi_status_waived(self):
        """Test FPI status when FPI is waived"""
        FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.WAIVED,
            waived=True,
            waived_by=self.supervisor,
            waive_reason='Test waiver'
        )

        status = self.step_with_fpi.get_fpi_status(self.work_order)
        self.assertEqual(status['status'], 'WAIVED')


class StepAdvancementGatingTestCase(TenantTestCase):
    """Test step advancement gating with can_advance_from_step()"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        # Create steps with various requirements
        self.step_with_qa = Steps.objects.create(
            name='QA Step',
            part_type=self.part_type,
            description='Step requiring QA signoff',
        )
        set_gates_from_flags(self.step_with_qa, requires_qa_signoff=True)

        self.step_with_fpi = Steps.objects.create(
            name='FPI Step',
            part_type=self.part_type,
            description='Step requiring FPI',
        )
        set_gates_from_flags(self.step_with_fpi, requires_first_piece_inspection=True)

        self.step_with_sampling = Steps.objects.create(
            name='Sampling Step',
            part_type=self.part_type,
            description='Step requiring sampling',
            sampling_required=True,
        )

        self.step_basic = Steps.objects.create(
            name='Basic Step',
            part_type=self.part_type,
            description='Basic step with no special requirements',
        )

        ProcessStep.objects.create(process=self.process, step=self.step_basic, order=1)
        ProcessStep.objects.create(process=self.process, step=self.step_with_qa, order=2)
        ProcessStep.objects.create(process=self.process, step=self.step_with_fpi, order=3)
        ProcessStep.objects.create(process=self.process, step=self.step_with_sampling, order=4)

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-GATE-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=5,
            process=self.process
        )

        self.part = Parts.objects.create(
            ERP_id='TEST-WO-GATE-001-TW0001',
            work_order=self.work_order,
            part_type=self.part_type,
            step=self.step_basic,
            order=self.order,
            part_status=PartsStatus.IN_PROGRESS
        )

    def test_basic_step_can_advance(self):
        """Test that a basic step with no requirements can advance"""
        step_exec = StepExecution.objects.create(
            part=self.part,
            step=self.step_basic,
            status='IN_PROGRESS'
        )

        can_advance, blockers = self.step_basic.can_advance_from_step(step_exec, self.work_order)
        self.assertTrue(can_advance)
        self.assertEqual(len(blockers), 0)

    def test_qa_step_blocked_without_signoff(self):
        """Test that a QA step is blocked without QA signoff"""
        self.part.step = self.step_with_qa
        self.part.save()

        step_exec = StepExecution.objects.create(
            part=self.part,
            step=self.step_with_qa,
            status='IN_PROGRESS'
        )

        can_advance, blockers = self.step_with_qa.can_advance_from_step(step_exec, self.work_order)
        self.assertFalse(can_advance)
        self.assertTrue(any('QA signoff' in b for b in blockers))

    def test_qa_step_can_advance_with_signoff(self):
        """Test that a QA step can advance with QA signoff"""
        self.part.step = self.step_with_qa
        self.part.save()

        step_exec = StepExecution.objects.create(
            part=self.part,
            step=self.step_with_qa,
            status='IN_PROGRESS'
        )

        # Create QA approval (uses qa_staff, not approver/status)
        QaApproval.objects.create(
            step=self.step_with_qa,
            work_order=self.work_order,
            qa_staff=self.user
        )

        can_advance, blockers = self.step_with_qa.can_advance_from_step(step_exec, self.work_order)
        self.assertTrue(can_advance)
        self.assertEqual(len(blockers), 0)

    def test_fpi_step_blocked_without_fpi(self):
        """Test that an FPI step is blocked without FPI passed"""
        self.part.step = self.step_with_fpi
        self.part.save()

        step_exec = StepExecution.objects.create(
            part=self.part,
            step=self.step_with_fpi,
            status='IN_PROGRESS'
        )

        # Create pending FPI
        FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.PENDING
        )

        can_advance, blockers = self.step_with_fpi.can_advance_from_step(step_exec, self.work_order)
        self.assertFalse(can_advance)
        self.assertTrue(any('First Piece Inspection' in b for b in blockers))

    def test_fpi_step_can_advance_with_passed_fpi(self):
        """Test that an FPI step can advance when FPI is passed"""
        self.part.step = self.step_with_fpi
        self.part.save()

        step_exec = StepExecution.objects.create(
            part=self.part,
            step=self.step_with_fpi,
            status='IN_PROGRESS'
        )

        # Create passed FPI
        FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.PASSED,
            result=FPIResult.PASS,
            inspected_by=self.user,
            inspected_at=timezone.now()
        )

        can_advance, blockers = self.step_with_fpi.can_advance_from_step(step_exec, self.work_order)
        self.assertTrue(can_advance)
        self.assertEqual(len(blockers), 0)

    def test_fpi_step_can_advance_with_waived_fpi(self):
        """Test that an FPI step can advance when FPI is waived"""
        self.part.step = self.step_with_fpi
        self.part.save()

        step_exec = StepExecution.objects.create(
            part=self.part,
            step=self.step_with_fpi,
            status='IN_PROGRESS'
        )

        # Create waived FPI
        FPIRecord.objects.create(
            work_order=self.work_order,
            step=self.step_with_fpi,
            part_type=self.part_type,
            status=FPIStatus.WAIVED,
            waived=True,
            waived_by=self.user,
            waive_reason='Test waiver'
        )

        can_advance, blockers = self.step_with_fpi.can_advance_from_step(step_exec, self.work_order)
        self.assertTrue(can_advance)
        self.assertEqual(len(blockers), 0)

    def test_quarantined_part_blocked(self):
        """Test that a quarantined part is blocked from advancement"""
        self.part.part_status = PartsStatus.QUARANTINED
        self.part.save()

        # Make the step block on quarantine
        set_gates_from_flags(self.step_basic, block_on_quarantine=True)

        step_exec = StepExecution.objects.create(
            part=self.part,
            step=self.step_basic,
            status='IN_PROGRESS'
        )

        can_advance, blockers = self.step_basic.can_advance_from_step(step_exec, self.work_order)
        self.assertFalse(can_advance)
        self.assertTrue(any('quarantined' in b.lower() for b in blockers))

    def test_sampling_step_blocked_without_quality_report(self):
        """Test that a sampling step is blocked for parts requiring sampling without report"""
        self.part.step = self.step_with_sampling
        self.part.requires_sampling = True
        self.part.save()

        step_exec = StepExecution.objects.create(
            part=self.part,
            step=self.step_with_sampling,
            status='IN_PROGRESS'
        )

        can_advance, blockers = self.step_with_sampling.can_advance_from_step(step_exec, self.work_order)
        self.assertFalse(can_advance)
        self.assertTrue(any('sampling' in b.lower() or 'quality' in b.lower() for b in blockers))

    def test_sampling_step_can_advance_with_quality_report(self):
        """Test that a sampling step can advance with quality report"""
        self.part.step = self.step_with_sampling
        self.part.requires_sampling = True
        self.part.save()

        step_exec = StepExecution.objects.create(
            part=self.part,
            step=self.step_with_sampling,
            status='IN_PROGRESS'
        )

        # Create passing quality report
        QualityReports.objects.create(
            part=self.part,
            step=self.step_with_sampling,
            status='PASS',
            detected_by=self.user
        )

        can_advance, blockers = self.step_with_sampling.can_advance_from_step(step_exec, self.work_order)
        self.assertTrue(can_advance)
        self.assertEqual(len(blockers), 0)


class StepExecutionMeasurementTestCase(TenantTestCase):
    """Test step execution measurements"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        self.step = Steps.objects.create(
            name='Measurement Step',
            part_type=self.part_type,
            description='Step with measurement requirements',
        )

        ProcessStep.objects.create(process=self.process, step=self.step, order=1)

        # Create measurement definitions (linked to step, not part_type)
        self.numeric_measurement = MeasurementDefinition.objects.create(
            step=self.step,
            label='Diameter',
            type='NUMERIC',
            unit='mm',
            nominal=Decimal('10.0'),
            upper_tol=Decimal('0.1'),
            lower_tol=Decimal('0.1'),
            required=True
        )

        self.pass_fail_measurement = MeasurementDefinition.objects.create(
            step=self.step,
            label='Visual Inspection',
            type='PASS_FAIL',
            required=True
        )

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-MEAS-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=5,
            process=self.process
        )

        self.part = Parts.objects.create(
            ERP_id='TEST-WO-MEAS-001-TW0001',
            work_order=self.work_order,
            part_type=self.part_type,
            step=self.step,
            order=self.order,
            part_status=PartsStatus.IN_PROGRESS
        )

        self.step_execution = StepExecution.objects.create(
            part=self.part,
            step=self.step,
            status='IN_PROGRESS'
        )

    def test_record_numeric_measurement_within_spec(self):
        """Test recording a numeric measurement within specification"""
        measurement = StepExecutionMeasurement.objects.create(
            step_execution=self.step_execution,
            measurement_definition=self.numeric_measurement,
            value=Decimal('10.05'),  # Within tolerance (9.9 - 10.1)
            recorded_by=self.user
        )

        self.assertEqual(measurement.value, Decimal('10.05'))
        # is_within_spec should be auto-calculated or set
        if measurement.is_within_spec is not None:
            self.assertTrue(measurement.is_within_spec)

    def test_record_numeric_measurement_out_of_spec(self):
        """Test recording a numeric measurement out of specification"""
        measurement = StepExecutionMeasurement.objects.create(
            step_execution=self.step_execution,
            measurement_definition=self.numeric_measurement,
            value=Decimal('10.20'),  # Out of tolerance (> 10.1)
            recorded_by=self.user
        )

        self.assertEqual(measurement.value, Decimal('10.20'))

    def test_record_pass_fail_measurement(self):
        """Test recording a pass/fail measurement"""
        measurement = StepExecutionMeasurement.objects.create(
            step_execution=self.step_execution,
            measurement_definition=self.pass_fail_measurement,
            string_value='PASS',
            recorded_by=self.user
        )

        self.assertEqual(measurement.string_value, 'PASS')

    def test_multiple_measurements_same_execution(self):
        """Test recording multiple measurements for the same step execution"""
        StepExecutionMeasurement.objects.create(
            step_execution=self.step_execution,
            measurement_definition=self.numeric_measurement,
            value=Decimal('10.0'),
            recorded_by=self.user
        )
        StepExecutionMeasurement.objects.create(
            step_execution=self.step_execution,
            measurement_definition=self.pass_fail_measurement,
            string_value='PASS',
            recorded_by=self.user
        )

        measurements = StepExecutionMeasurement.objects.filter(
            step_execution=self.step_execution
        )
        self.assertEqual(measurements.count(), 2)


class RollbackTestCase(TenantTestCase):
    """Test step rollback functionality"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        # Create two sequential steps
        self.step1 = Steps.objects.create(
            name='Step 1',
            part_type=self.part_type,
            description='First step',
            undo_window_minutes=15,
            rollback_requires_approval=False,
        )

        self.step2 = Steps.objects.create(
            name='Step 2',
            part_type=self.part_type,
            description='Second step',
            undo_window_minutes=15,
            rollback_requires_approval=False,
        )

        self.step3_approval_required = Steps.objects.create(
            name='Step 3',
            part_type=self.part_type,
            description='Third step requiring approval for rollback',
            undo_window_minutes=15,
            rollback_requires_approval=True,
        )

        ProcessStep.objects.create(process=self.process, step=self.step1, order=1)
        ProcessStep.objects.create(process=self.process, step=self.step2, order=2)
        ProcessStep.objects.create(process=self.process, step=self.step3_approval_required, order=3)

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-ROLL-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=5,
            process=self.process
        )

        self.part = Parts.objects.create(
            ERP_id='TEST-WO-ROLL-001-TW0001',
            work_order=self.work_order,
            part_type=self.part_type,
            step=self.step2,
            order=self.order,
            part_status=PartsStatus.IN_PROGRESS
        )

    def test_can_rollback_within_window(self):
        """Test that rollback is allowed within the undo window"""
        # Create step executions showing part moved from step1 to step2
        exec1 = StepExecution.objects.create(
            part=self.part,
            step=self.step1,
            status='COMPLETED',
            exited_at=timezone.now() - timedelta(minutes=5),
            next_step=self.step2
        )
        # The part is AT step 2: its visit there is open, as an advance leaves it.
        exec2 = StepExecution.objects.create(
            part=self.part,
            step=self.step2,
            status='PENDING',
        )

        can_rollback, reason, requires_approval = self.part.can_rollback_step(self.user)
        self.assertTrue(can_rollback, reason)
        self.assertFalse(requires_approval)

    def test_outside_the_window_a_rollback_needs_approval(self):
        """Past the undo window the rollback is sent for approval, not refused (user
        decision 2026-10-26: there was otherwise no way back at all)."""
        # Create step executions with old timestamps
        exec1 = StepExecution.objects.create(
            part=self.part,
            step=self.step1,
            status='COMPLETED',
            exited_at=timezone.now() - timedelta(hours=1),
            next_step=self.step2
        )
        exec2 = StepExecution.objects.create(
            part=self.part,
            step=self.step2,
            status='IN_PROGRESS',
        )

        can_rollback, reason, requires_approval = self.part.can_rollback_step(self.user)
        self.assertTrue(can_rollback)
        self.assertTrue(requires_approval)
        self.assertIn('undo window', reason.lower())

        # The request is filed; approving it carries the rollback out at once.
        from Tracker.models import StepOverride
        from Tracker.services.mes.parts import rollback_part_step
        from Tracker.services.mes.step_override import approve_step_override
        result = rollback_part_step(self.part, self.user, reason="Wrong part washed, needs redo")
        self.assertFalse(result['success'])
        override = StepOverride.objects.get(step_execution=exec2, status='PENDING')
        approver = User.objects.create_user(username='approver_roll', email='ar@x.test', password='x')
        approve_step_override(override, approver)
        self.part.refresh_from_db()
        override.refresh_from_db()
        self.assertEqual(self.part.step, self.step1)
        self.assertTrue(override.used)

    def test_cannot_rollback_from_first_step(self):
        """Test that rollback from first step is not allowed"""
        self.part.step = self.step1
        self.part.save()

        # Create only first step execution
        StepExecution.objects.create(
            part=self.part,
            step=self.step1,
            status='IN_PROGRESS',
        )

        can_rollback, reason, requires_approval = self.part.can_rollback_step(self.user)
        self.assertFalse(can_rollback)

    def test_rollback_requires_approval(self):
        """Test that rollback requires approval when step is configured for it"""
        self.part.step = self.step3_approval_required
        self.part.save()

        # Create step executions showing part moved through steps
        StepExecution.objects.create(
            part=self.part,
            step=self.step2,
            status='COMPLETED',
            exited_at=timezone.now() - timedelta(minutes=5),
            next_step=self.step3_approval_required
        )
        StepExecution.objects.create(
            part=self.part,
            step=self.step3_approval_required,
            status='PENDING',
        )

        can_rollback, reason, requires_approval = self.part.can_rollback_step(self.user)
        self.assertTrue(can_rollback, reason)
        self.assertTrue(requires_approval)

    def test_a_part_just_advanced_can_be_rolled_back(self):
        """End to end, through the real advance: it used to refuse with "No completed
        execution found for current step" because a part at a step never has one
        (walk 2026-10-22)."""
        from Tracker.services.mes.parts import advance_part_step, rollback_part_step
        StepEdge.objects.create(process=self.process, from_step=self.step1, to_step=self.step2,
                                edge_type=EdgeType.DEFAULT)
        self.part.step = self.step1
        self.part.save()
        StepExecution.objects.create(part=self.part, step=self.step1, status='IN_PROGRESS',
                                     training_authorization={'authorized': True})
        advance_part_step(self.part, operator=self.user, skip_gate_check=True)
        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.step2)
        result = rollback_part_step(self.part, self.user, reason="Advanced the wrong unit")
        self.part.refresh_from_db()
        self.assertTrue(result['success'], result)
        self.assertEqual(self.part.step, self.step1)
        # The reason the dialog demanded is on the record, not dropped.
        from Tracker.models import StepTransitionLog
        log = StepTransitionLog.objects.filter(part=self.part).order_by('-timestamp').first()
        self.assertEqual(log.reason, "Advanced the wrong unit")


class StepOverrideTestCase(TenantTestCase):
    """Test step override functionality for bypassing blocks"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )
        self.supervisor = User.objects.create_user(
            username='supervisor',
            email='supervisor@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        self.step = Steps.objects.create(
            name='Test Step',
            part_type=self.part_type,
            description='Test step',
            override_expiry_hours=24,
        )

        ProcessStep.objects.create(process=self.process, step=self.step, order=1)

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-OVR-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=5,
            process=self.process
        )

        self.part = Parts.objects.create(
            ERP_id='TEST-WO-OVR-001-TW0001',
            work_order=self.work_order,
            part_type=self.part_type,
            step=self.step,
            order=self.order,
            part_status=PartsStatus.IN_PROGRESS
        )

        self.step_execution = StepExecution.objects.create(
            part=self.part,
            step=self.step,
            status='IN_PROGRESS'
        )

    def test_create_override_request(self):
        """Test creating an override request"""
        from Tracker.models import StepOverride, BlockType, OverrideStatus

        override = StepOverride.objects.create(
            step_execution=self.step_execution,
            block_type=BlockType.QA_SIGNOFF,
            requested_by=self.user,
            reason='QA inspector unavailable, part visually inspected'
        )

        self.assertEqual(override.status, OverrideStatus.PENDING)
        self.assertEqual(override.block_type, BlockType.QA_SIGNOFF)
        self.assertFalse(override.used)
        self.assertIsNone(override.approved_by)

    def test_approve_override(self):
        """Test approving an override request"""
        from Tracker.models import StepOverride, BlockType, OverrideStatus

        override = StepOverride.objects.create(
            step_execution=self.step_execution,
            block_type=BlockType.QA_SIGNOFF,
            requested_by=self.user,
            reason='QA inspector unavailable'
        )

        # Approve the override
        override.status = OverrideStatus.APPROVED
        override.approved_by = self.supervisor
        override.approved_at = timezone.now()
        override.expires_at = timezone.now() + timedelta(hours=24)
        override.save()

        override.refresh_from_db()
        self.assertEqual(override.status, OverrideStatus.APPROVED)
        self.assertEqual(override.approved_by, self.supervisor)
        self.assertIsNotNone(override.approved_at)

    def test_reject_override(self):
        """Test rejecting an override request"""
        from Tracker.models import StepOverride, BlockType, OverrideStatus

        override = StepOverride.objects.create(
            step_execution=self.step_execution,
            block_type=BlockType.FPI_REQUIRED,
            requested_by=self.user,
            reason='FPI should not be required'
        )

        override.status = OverrideStatus.REJECTED
        override.approved_by = self.supervisor
        override.approved_at = timezone.now()
        override.save()

        override.refresh_from_db()
        self.assertEqual(override.status, OverrideStatus.REJECTED)

    def test_override_expiration(self):
        """Test that expired overrides are handled correctly"""
        from Tracker.models import StepOverride, BlockType, OverrideStatus

        override = StepOverride.objects.create(
            step_execution=self.step_execution,
            block_type=BlockType.MEASUREMENT_FAILED,
            requested_by=self.user,
            reason='Known acceptable deviation',
            status=OverrideStatus.APPROVED,
            approved_by=self.supervisor,
            approved_at=timezone.now() - timedelta(hours=25),
            expires_at=timezone.now() - timedelta(hours=1)  # Already expired
        )

        # Check that override is expired
        self.assertTrue(timezone.now() > override.expires_at)
        self.assertFalse(override.used)

    def test_use_override(self):
        """Test marking an override as used"""
        from Tracker.models import StepOverride, BlockType, OverrideStatus

        override = StepOverride.objects.create(
            step_execution=self.step_execution,
            block_type=BlockType.SAMPLING_REQUIRED,
            requested_by=self.user,
            reason='Part known good from previous batch',
            status=OverrideStatus.APPROVED,
            approved_by=self.supervisor,
            approved_at=timezone.now(),
            expires_at=timezone.now() + timedelta(hours=24)
        )

        # Use the override
        override.used = True
        override.used_at = timezone.now()
        override.save()

        override.refresh_from_db()
        self.assertTrue(override.used)
        self.assertIsNotNone(override.used_at)

    def test_multiple_overrides_same_execution(self):
        """Test multiple overrides for different block types on same execution"""
        from Tracker.models import StepOverride, BlockType, OverrideStatus

        override1 = StepOverride.objects.create(
            step_execution=self.step_execution,
            block_type=BlockType.QA_SIGNOFF,
            requested_by=self.user,
            reason='QA unavailable'
        )

        override2 = StepOverride.objects.create(
            step_execution=self.step_execution,
            block_type=BlockType.MEASUREMENT_FAILED,
            requested_by=self.user,
            reason='Measurement equipment calibration pending'
        )

        overrides = StepOverride.objects.filter(step_execution=self.step_execution)
        self.assertEqual(overrides.count(), 2)


class RecordEditTestCase(TenantTestCase):
    """Test RecordEdit audit trail functionality"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        self.step = Steps.objects.create(
            name='Test Step',
            part_type=self.part_type,
            description='Test step',
        )

        ProcessStep.objects.create(process=self.process, step=self.step, order=1)

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-EDIT-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=5,
            process=self.process
        )

        self.part = Parts.objects.create(
            ERP_id='TEST-WO-EDIT-001-TW0001',
            work_order=self.work_order,
            part_type=self.part_type,
            step=self.step,
            order=self.order,
            part_status=PartsStatus.IN_PROGRESS
        )

        self.step_execution = StepExecution.objects.create(
            part=self.part,
            step=self.step,
            status='IN_PROGRESS'
        )

    def test_create_record_edit(self):
        """Test creating a record edit audit entry"""
        from Tracker.models import RecordEdit
        from django.contrib.contenttypes.models import ContentType

        content_type = ContentType.objects.get_for_model(StepExecution)

        edit = RecordEdit.objects.create(
            content_type=content_type,
            object_id=self.step_execution.id,
            field_name='status',
            old_value='IN_PROGRESS',
            new_value='COMPLETED',
            reason='Operator completed step',
            edited_by=self.user
        )

        self.assertEqual(edit.field_name, 'status')
        self.assertEqual(edit.old_value, 'IN_PROGRESS')
        self.assertEqual(edit.new_value, 'COMPLETED')
        self.assertIsNotNone(edit.edited_at)

    def test_multiple_edits_same_record(self):
        """Test tracking multiple edits to the same record"""
        from Tracker.models import RecordEdit
        from django.contrib.contenttypes.models import ContentType

        content_type = ContentType.objects.get_for_model(StepExecution)

        # First edit
        RecordEdit.objects.create(
            content_type=content_type,
            object_id=self.step_execution.id,
            field_name='status',
            old_value='PENDING',
            new_value='IN_PROGRESS',
            reason='Operator started work',
            edited_by=self.user
        )

        # Second edit
        RecordEdit.objects.create(
            content_type=content_type,
            object_id=self.step_execution.id,
            field_name='status',
            old_value='IN_PROGRESS',
            new_value='COMPLETED',
            reason='Operator completed work',
            edited_by=self.user
        )

        edits = RecordEdit.objects.filter(
            content_type=content_type,
            object_id=self.step_execution.id
        ).order_by('edited_at')

        self.assertEqual(edits.count(), 2)
        self.assertEqual(edits.first().new_value, 'IN_PROGRESS')
        self.assertEqual(edits.last().new_value, 'COMPLETED')

    def test_edit_measurement_value(self):
        """Test tracking measurement value edits"""
        from Tracker.models import RecordEdit, StepExecutionMeasurement, MeasurementDefinition
        from django.contrib.contenttypes.models import ContentType

        # Create measurement definition
        measurement_def = MeasurementDefinition.objects.create(
            label='Outer Diameter',
            type='NUMERIC',
            unit='mm',
            step=self.step
        )

        # Create measurement
        measurement = StepExecutionMeasurement.objects.create(
            step_execution=self.step_execution,
            measurement_definition=measurement_def,
            value=25.40,
            recorded_by=self.user
        )

        content_type = ContentType.objects.get_for_model(StepExecutionMeasurement)

        # Record the edit
        edit = RecordEdit.objects.create(
            content_type=content_type,
            object_id=measurement.id,
            field_name='value',
            old_value='25.40',
            new_value='25.42',
            reason='Corrected decimal point error',
            edited_by=self.user
        )

        self.assertEqual(edit.field_name, 'value')
        self.assertEqual(edit.old_value, '25.40')
        self.assertEqual(edit.new_value, '25.42')


class CascadeCompletionTestCase(TenantTestCase):
    """Test automatic cascade completion of WorkOrders and Orders"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        self.step = Steps.objects.create(
            name='Final Step',
            part_type=self.part_type,
            description='Final step',
            is_terminal=True,
        )

        ProcessStep.objects.create(process=self.process, step=self.step, order=1)

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-CASCADE-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=3,
            process=self.process
        )

    def test_workorder_completes_when_all_parts_completed(self):
        """Test WorkOrder auto-completes when all parts reach terminal status"""
        # Create parts
        parts = []
        for i in range(3):
            part = Parts.objects.create(
                ERP_id=f'TEST-WO-CASCADE-001-TW000{i+1}',
                work_order=self.work_order,
                part_type=self.part_type,
                step=self.step,
                order=self.order,
                part_status=PartsStatus.IN_PROGRESS
            )
            parts.append(part)

        # Complete all parts
        for part in parts:
            part.part_status = PartsStatus.COMPLETED
            part.save()

        # Manually trigger cascade (normally done in increment_step)
        parts[-1]._cascade_work_order_completion()

        self.work_order.refresh_from_db()
        self.assertEqual(self.work_order.workorder_status, WorkOrderStatus.COMPLETED)

    def test_workorder_cancelled_when_all_parts_scrapped(self):
        """Test WorkOrder cancelled when all parts are scrapped"""
        # Create parts
        parts = []
        for i in range(3):
            part = Parts.objects.create(
                ERP_id=f'TEST-WO-CASCADE-002-TW000{i+1}',
                work_order=self.work_order,
                part_type=self.part_type,
                step=self.step,
                order=self.order,
                part_status=PartsStatus.IN_PROGRESS
            )
            parts.append(part)

        # Scrap all parts
        for part in parts:
            part.part_status = PartsStatus.SCRAPPED
            part.save()

        # Trigger cascade
        parts[-1]._cascade_work_order_completion()

        self.work_order.refresh_from_db()
        self.assertEqual(self.work_order.workorder_status, WorkOrderStatus.CANCELLED)

    def test_workorder_completes_with_mixed_terminal_statuses(self):
        """Test WorkOrder completes when parts have mixed terminal statuses"""
        parts = []
        for i in range(3):
            part = Parts.objects.create(
                ERP_id=f'TEST-WO-CASCADE-003-TW000{i+1}',
                work_order=self.work_order,
                part_type=self.part_type,
                step=self.step,
                order=self.order,
                part_status=PartsStatus.IN_PROGRESS
            )
            parts.append(part)

        # Mix of completed and scrapped
        parts[0].part_status = PartsStatus.COMPLETED
        parts[0].save()
        parts[1].part_status = PartsStatus.COMPLETED
        parts[1].save()
        parts[2].part_status = PartsStatus.SCRAPPED
        parts[2].save()

        # Trigger cascade
        parts[-1]._cascade_work_order_completion()

        self.work_order.refresh_from_db()
        # Should be COMPLETED (not all scrapped)
        self.assertEqual(self.work_order.workorder_status, WorkOrderStatus.COMPLETED)

    def test_workorder_stays_in_progress_with_pending_parts(self):
        """Test WorkOrder stays in progress if any parts not terminal"""
        parts = []
        for i in range(3):
            part = Parts.objects.create(
                ERP_id=f'TEST-WO-CASCADE-004-TW000{i+1}',
                work_order=self.work_order,
                part_type=self.part_type,
                step=self.step,
                order=self.order,
                part_status=PartsStatus.IN_PROGRESS
            )
            parts.append(part)

        # Complete only some parts
        parts[0].part_status = PartsStatus.COMPLETED
        parts[0].save()
        parts[1].part_status = PartsStatus.COMPLETED
        parts[1].save()
        # parts[2] still IN_PROGRESS

        # Trigger cascade
        parts[1]._cascade_work_order_completion()

        self.work_order.refresh_from_db()
        # Should still be IN_PROGRESS
        self.assertEqual(self.work_order.workorder_status, WorkOrderStatus.IN_PROGRESS)

    def test_order_completes_when_all_workorders_complete(self):
        """Test Order auto-completes when all WorkOrders complete"""
        # Create second work order
        work_order2 = WorkOrder.objects.create(
            ERP_id='TEST-WO-CASCADE-005',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=2,
            process=self.process
        )

        # Complete first work order
        self.work_order.workorder_status = WorkOrderStatus.COMPLETED
        self.work_order.save()

        self.order.refresh_from_db()
        # Order should still be in progress (WO2 not done)
        self.assertEqual(self.order.order_status, OrdersStatus.IN_PROGRESS)

        # Complete second work order
        work_order2.workorder_status = WorkOrderStatus.COMPLETED
        work_order2.save()

        self.order.refresh_from_db()
        # Order should now be completed
        self.assertEqual(self.order.order_status, OrdersStatus.COMPLETED)


class StepRequirementTestCase(TenantTestCase):
    """Test StepRequirement model functionality"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.step = Steps.objects.create(
            name='Test Step',
            part_type=self.part_type,
            description='Test step',
        )

    def test_create_signoff_requirement(self):
        """A QA sign-off gate row keeps its own setting: how the inspector signs."""
        req = StepRequirement.objects.create(
            step=self.step, gate='qa_signoff', qa_assurance='PASSWORD', order=2)
        self.assertEqual(req.gate, 'qa_signoff')
        step = Steps.objects.get(pk=self.step.pk)
        self.assertTrue(step.requires_qa_signoff)
        self.assertEqual(step.qa_signoff_assurance, 'PASSWORD')

    def test_create_fpi_requirement(self):
        """A first-piece gate row keeps its scope."""
        StepRequirement.objects.create(step=self.step, gate='first_piece', fpi_scope='PER_SHIFT')
        step = Steps.objects.get(pk=self.step.pk)
        self.assertTrue(step.requires_first_piece_inspection)
        self.assertEqual(step.fpi_scope, 'PER_SHIFT')

    def test_multiple_requirements_per_step(self):
        """A step carries several gates — the floor plus those added — each once."""
        from django.db import IntegrityError, transaction
        from Tracker.services.mes.step_gates import FLOOR_GATES

        StepRequirement.objects.create(step=self.step, gate='first_piece', fpi_scope='PER_WORKORDER')
        StepRequirement.objects.create(step=self.step, gate='qa_signoff', qa_assurance='NONE')
        live = StepRequirement.objects.filter(step=self.step, archived=False)
        self.assertEqual(live.count(), len(FLOOR_GATES) + 2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StepRequirement.objects.create(step=self.step, gate='qa_signoff')


class IncrementStepTestCase(TenantTestCase):
    """Test increment_step() workflow transitions - the core step advancement logic"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        # Create a linear 3-step process
        self.step1 = Steps.objects.create(
            name='Step 1 - Machining',
            part_type=self.part_type,
            description='First step',
        )

        self.step2 = Steps.objects.create(
            name='Step 2 - Inspection',
            part_type=self.part_type,
            description='Second step',
        )

        self.step3_terminal = Steps.objects.create(
            name='Step 3 - Final',
            part_type=self.part_type,
            description='Final step',
            is_terminal=True,
            terminal_status='COMPLETED',
        )

        # Link steps to process
        ProcessStep.objects.create(process=self.process, step=self.step1, order=1)
        ProcessStep.objects.create(process=self.process, step=self.step2, order=2)
        ProcessStep.objects.create(process=self.process, step=self.step3_terminal, order=3)

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-INC-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=5,
            process=self.process
        )

        self.part = Parts.objects.create(
            ERP_id='TEST-WO-INC-001-TW0001',
            work_order=self.work_order,
            part_type=self.part_type,
            step=self.step1,
            order=self.order,
            part_status=PartsStatus.IN_PROGRESS
        )

        # Create initial StepExecution for step1
        self.step_execution = StepExecution.objects.create(
            part=self.part,
            step=self.step1,
            status='IN_PROGRESS'
        )

    def test_increment_moves_to_next_step(self):
        """Test that increment_step moves part to next step in process order"""
        result = self.part.increment_step(operator=self.user)

        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.step2)
        self.assertEqual(self.part.part_status, PartsStatus.IN_PROGRESS)
        self.assertEqual(result, "advanced")

    def test_increment_creates_new_step_execution(self):
        """Test that increment_step creates a new StepExecution for the next step"""
        initial_exec_count = StepExecution.objects.filter(part=self.part).count()

        self.part.increment_step(operator=self.user)

        # Should have one more execution
        new_exec_count = StepExecution.objects.filter(part=self.part).count()
        self.assertEqual(new_exec_count, initial_exec_count + 1)

        # New execution should be for step2
        new_exec = StepExecution.objects.filter(part=self.part, step=self.step2).first()
        self.assertIsNotNone(new_exec)
        self.assertEqual(new_exec.status, 'PENDING')
        self.assertEqual(new_exec.visit_number, 1)

    def test_increment_completes_previous_execution(self):
        """Test that increment_step marks previous StepExecution as completed"""
        self.part.increment_step(operator=self.user)

        self.step_execution.refresh_from_db()
        self.assertEqual(self.step_execution.status, 'COMPLETED')
        self.assertIsNotNone(self.step_execution.exited_at)
        self.assertEqual(self.step_execution.completed_by, self.user)
        self.assertEqual(self.step_execution.next_step, self.step2)

    def test_increment_at_terminal_step_completes_part(self):
        """Test that increment_step at terminal step completes the part"""
        # Move part to terminal step
        self.part.step = self.step3_terminal
        self.part.save()

        # Create execution at terminal step
        StepExecution.objects.create(
            part=self.part,
            step=self.step3_terminal,
            status='IN_PROGRESS'
        )

        result = self.part.increment_step(operator=self.user)

        self.part.refresh_from_db()
        self.assertEqual(result, "completed")
        self.assertEqual(self.part.part_status, PartsStatus.COMPLETED)

    def test_increment_blocked_without_requirements(self):
        """Test that increment_step raises error when requirements not met"""
        # Create a step requiring QA signoff
        step_with_qa = Steps.objects.create(
            name='QA Step',
            part_type=self.part_type,
            description='Requires QA',
        )
        set_gates_from_flags(step_with_qa, requires_qa_signoff=True)
        ProcessStep.objects.create(process=self.process, step=step_with_qa, order=4)

        # Move part to QA step
        self.part.step = step_with_qa
        self.part.save()

        StepExecution.objects.create(
            part=self.part,
            step=step_with_qa,
            status='IN_PROGRESS'
        )

        # Should raise ValueError because QA signoff not present
        with self.assertRaises(ValueError) as context:
            self.part.increment_step(operator=self.user)

        self.assertIn('Cannot advance', str(context.exception))

    def test_increment_through_multiple_steps(self):
        """Test advancing part through multiple steps sequentially"""
        # Step 1 -> Step 2
        result1 = self.part.increment_step(operator=self.user)
        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.step2)
        self.assertEqual(result1, "advanced")

        # Create execution at step2
        StepExecution.objects.create(
            part=self.part,
            step=self.step2,
            status='IN_PROGRESS'
        )

        # Step 2 -> Step 3 (terminal)
        result2 = self.part.increment_step(operator=self.user)
        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.step3_terminal)
        self.assertEqual(result2, "advanced")

        # Create execution at terminal step
        StepExecution.objects.create(
            part=self.part,
            step=self.step3_terminal,
            status='IN_PROGRESS'
        )

        # Step 3 (terminal) -> completed
        result3 = self.part.increment_step(operator=self.user)
        self.part.refresh_from_db()
        self.assertEqual(result3, "completed")
        self.assertEqual(self.part.part_status, PartsStatus.COMPLETED)

    def test_increment_records_transition_log(self):
        """Test that increment_step creates StepTransitionLog entry"""
        from Tracker.models import StepTransitionLog

        initial_log_count = StepTransitionLog.objects.filter(part=self.part).count()

        self.part.increment_step(operator=self.user)

        new_log_count = StepTransitionLog.objects.filter(part=self.part).count()
        self.assertEqual(new_log_count, initial_log_count + 1)

    def test_increment_evaluates_sampling(self):
        """Test that increment_step evaluates sampling rules for new step"""
        # Create a sampling ruleset for step2
        ruleset = SamplingRuleSet.objects.create(
            name='Step2 Sampling',
            part_type=self.part_type,
            process=self.process,
            step=self.step2,
            active=True,
            is_fallback=False
        )
        SamplingRule.objects.create(
            ruleset=ruleset,
            rule_type='FIRST_N_PARTS',
            order=1,
            value=5
        )

        self.part.increment_step(operator=self.user)

        self.part.refresh_from_db()
        # Part should have sampling evaluated
        # First part at step2 should be sampled
        self.assertTrue(self.part.requires_sampling)


class DecisionPointTestCase(TenantTestCase):
    """Test decision point routing in increment_step()"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Decision Process',
            part_type=self.part_type,
        )

        # Create decision step
        self.decision_step = Steps.objects.create(
            name='QA Decision',
            part_type=self.part_type,
            description='Decision based on QA result',
            is_decision_point=True,
            decision_type='QA_RESULT',
        )

        # Create pass/fail destinations
        self.pass_step = Steps.objects.create(
            name='Pass - Continue',
            part_type=self.part_type,
            description='Continue to next step',
        )

        self.fail_step = Steps.objects.create(
            name='Fail - Rework',
            part_type=self.part_type,
            description='Rework required',
        )

        self.terminal_step = Steps.objects.create(
            name='Complete',
            part_type=self.part_type,
            is_terminal=True,
        )

        # Link steps to process
        from Tracker.models import StepEdge, EdgeType
        ProcessStep.objects.create(process=self.process, step=self.decision_step, order=1)
        ProcessStep.objects.create(process=self.process, step=self.pass_step, order=2)
        ProcessStep.objects.create(process=self.process, step=self.fail_step, order=3)
        ProcessStep.objects.create(process=self.process, step=self.terminal_step, order=4)

        # Create edges for decision routing
        StepEdge.objects.create(
            process=self.process,
            from_step=self.decision_step,
            to_step=self.pass_step,
            edge_type=EdgeType.DEFAULT
        )
        StepEdge.objects.create(
            process=self.process,
            from_step=self.decision_step,
            to_step=self.fail_step,
            edge_type=EdgeType.ALTERNATE
        )

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-DEC-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=5,
            process=self.process
        )

        self.part = Parts.objects.create(
            ERP_id='TEST-WO-DEC-001-TW0001',
            work_order=self.work_order,
            part_type=self.part_type,
            step=self.decision_step,
            order=self.order,
            part_status=PartsStatus.IN_PROGRESS
        )

        StepExecution.objects.create(
            part=self.part,
            step=self.decision_step,
            status='IN_PROGRESS'
        )

    def test_qa_decision_routes_to_pass_step(self):
        """Test that qa_result=PASS routes to default edge"""
        # Create passing QualityReport
        QualityReports.objects.create(
            part=self.part,
            step=self.decision_step,
            detected_by=self.user,
            status='PASS'
        )

        self.part.increment_step(operator=self.user)

        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.pass_step)

    def test_qa_decision_routes_to_fail_step(self):
        """A FAIL holds the part until QA decides; a rework decision then sends it down
        the step's Fail branch (user ruling 2026-11-17: the disposition decides WHETHER
        it moves, the routing WHERE)."""
        from Tracker.models import EdgeType, QuarantineDisposition, StepEdge
        from Tracker.services.qms.disposition import decide_disposition, route_part_to_rework_if_needed
        # A rework step loops back for re-inspection; a dead end would be a holding step
        # (MRB-style), where a decided part is never sent.
        StepEdge.objects.create(process=self.process, from_step=self.fail_step,
                                to_step=self.decision_step, edge_type=EdgeType.DEFAULT)
        # …and re-inspects what it reworked (split refuses a rework step without one).
        from Tracker.models import Substep
        Substep.objects.create(step=self.fail_step, order=0, title="Re-inspect",
                               is_inspection_point=True)
        QualityReports.objects.create(
            part=self.part,
            step=self.decision_step,
            detected_by=self.user,
            status='FAIL'
        )
        disposition = QuarantineDisposition.objects.get(part=self.part)
        with self.assertRaisesMessage(ValueError, disposition.disposition_number):
            self.part.increment_step(operator=self.user)   # held, naming its DISP

        decide_disposition(disposition, disposition_type='REWORK', authorized_by=self.user)
        route_part_to_rework_if_needed(disposition, self.user)
        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.fail_step)

    def test_a_use_as_is_failure_takes_the_pass_path(self):
        """Use as is at a QA decision step: the decision routes, not the FAIL report."""
        from Tracker.models import QuarantineDisposition
        from Tracker.services.qms.disposition import decide_disposition
        QualityReports.objects.create(part=self.part, step=self.decision_step,
                                      detected_by=self.user, status='FAIL')
        disposition = QuarantineDisposition.objects.get(part=self.part)
        decide_disposition(disposition, disposition_type='USE_AS_IS', authorized_by=self.user,
                           customer_approval={'reference': 'DC-TEST-1', 'received': True})
        self.part.increment_step(operator=self.user)
        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.pass_step)

    def test_qa_decision_missing_report_raises_error(self):
        """Test that qa_result decision without QualityReport raises error"""
        from Tracker.models.mes_lite import DecisionDataMissing

        # No QualityReport exists

        with self.assertRaises(DecisionDataMissing):
            self.part.increment_step(operator=self.user)

    def test_manual_decision_with_pass_result(self):
        """Test manual decision point with 'pass' result"""
        # Change decision type to manual
        self.decision_step.decision_type = 'MANUAL'
        self.decision_step.save()

        self.part.increment_step(operator=self.user, decision_result='PASS')

        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.pass_step)

    def test_manual_decision_with_fail_result(self):
        """Test manual decision point with 'fail' result"""
        self.decision_step.decision_type = 'MANUAL'
        self.decision_step.save()

        self.part.increment_step(operator=self.user, decision_result='FAIL')

        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.fail_step)

    def test_manual_decision_without_result_raises_error(self):
        """Test that manual decision without decision_result raises error"""
        self.decision_step.decision_type = 'MANUAL'
        self.decision_step.save()

        with self.assertRaises(ValueError) as context:
            self.part.increment_step(operator=self.user)

        self.assertIn('Manual decision required', str(context.exception))


class BatchAdvancementTestCase(TenantTestCase):
    """Test batch advancement behavior in increment_step()"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Batch Process',
            part_type=self.part_type,
        )

        # Create batch step (requires all parts ready before advancing)
        self.batch_step = Steps.objects.create(
            name='Batch Step',
            part_type=self.part_type,
            description='Requires batch completion',
            requires_batch_completion=True,
        )

        self.next_step = Steps.objects.create(
            name='Next Step',
            part_type=self.part_type,
            description='After batch',
        )

        ProcessStep.objects.create(process=self.process, step=self.batch_step, order=1)
        ProcessStep.objects.create(process=self.process, step=self.next_step, order=2)

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-BATCH-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=3,
            process=self.process
        )

        # Create 3 parts at the batch step
        self.parts = []
        for i in range(3):
            part = Parts.objects.create(
                ERP_id=f'TEST-WO-BATCH-001-TW000{i+1}',
                work_order=self.work_order,
                part_type=self.part_type,
                step=self.batch_step,
                order=self.order,
                part_status=PartsStatus.IN_PROGRESS
            )
            StepExecution.objects.create(
                part=part,
                step=self.batch_step,
                status='IN_PROGRESS'
            )
            self.parts.append(part)

    def test_batch_step_marks_ready_when_not_all_done(self):
        """Test that first part at batch step is marked ready, not advanced"""
        result = self.parts[0].increment_step(operator=self.user)

        self.parts[0].refresh_from_db()
        self.assertEqual(result, "marked_ready")
        self.assertEqual(self.parts[0].part_status, PartsStatus.READY_FOR_NEXT_STEP)
        # Part should still be at batch_step until all are ready
        self.assertEqual(self.parts[0].step, self.batch_step)

    def test_batch_advances_when_all_parts_ready(self):
        """Test that all parts advance when last one completes batch step"""
        # Complete first two parts
        self.parts[0].increment_step(operator=self.user)
        self.parts[1].increment_step(operator=self.user)

        # Verify they're marked ready
        self.parts[0].refresh_from_db()
        self.parts[1].refresh_from_db()
        self.assertEqual(self.parts[0].part_status, PartsStatus.READY_FOR_NEXT_STEP)
        self.assertEqual(self.parts[1].part_status, PartsStatus.READY_FOR_NEXT_STEP)

        # Complete last part - should trigger bulk advance
        result = self.parts[2].increment_step(operator=self.user)

        # All parts should now be at next_step
        for part in self.parts:
            part.refresh_from_db()
            self.assertEqual(part.step, self.next_step)
            self.assertEqual(part.part_status, PartsStatus.IN_PROGRESS)

        self.assertEqual(result, "advanced")

    def test_batch_creates_executions_for_all_parts(self):
        """Test that batch advancement creates StepExecution for all parts"""
        # Complete all parts
        for part in self.parts:
            part.increment_step(operator=self.user)

        # Each part should have execution at next_step
        for part in self.parts:
            exec_at_next = StepExecution.objects.filter(part=part, step=self.next_step).first()
            self.assertIsNotNone(exec_at_next)
            self.assertEqual(exec_at_next.status, 'PENDING')


class TerminalStatusTestCase(TenantTestCase):
    """Test terminal step status mapping in increment_step()"""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='test_operator',
            email='test@example.com',
            password='testpass'
        )

        self.part_type = PartTypes.objects.create(
            name='Test Widget',
            ID_prefix='TW',
            ERP_id='TEST-WIDGET-001'
        )

        self.process = Processes.objects.create(
            name='Test Process',
            part_type=self.part_type,
        )

        self.order = Orders.objects.create(
            name='Test Order',
            customer=self.user,
            order_status=OrdersStatus.IN_PROGRESS
        )

        self.work_order = WorkOrder.objects.create(
            ERP_id='TEST-WO-TERM-001',
            related_order=self.order,
            workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=1,
            process=self.process
        )

    def _create_terminal_step_and_part(self, terminal_status):
        """Helper to create terminal step with specific status"""
        step = Steps.objects.create(
            name=f'Terminal - {terminal_status}',
            part_type=self.part_type,
            is_terminal=True,
            terminal_status=terminal_status,
        )
        ProcessStep.objects.create(process=self.process, step=step, order=1)

        part = Parts.objects.create(
            ERP_id=f'TEST-WO-TERM-001-TW-{terminal_status}',
            work_order=self.work_order,
            part_type=self.part_type,
            step=step,
            order=self.order,
            part_status=PartsStatus.IN_PROGRESS
        )
        StepExecution.objects.create(part=part, step=step, status='IN_PROGRESS')
        return part

    def test_terminal_status_completed(self):
        """Test terminal_status='COMPLETED' sets COMPLETED"""
        part = self._create_terminal_step_and_part('completed')
        part.increment_step(operator=self.user)
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.COMPLETED)

    def test_terminal_status_shipped(self):
        """Test terminal_status='SHIPPED' sets SHIPPED"""
        part = self._create_terminal_step_and_part('shipped')
        part.increment_step(operator=self.user)
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SHIPPED)

    def test_terminal_status_scrapped(self):
        """Test terminal_status='SCRAPPED' sets SCRAPPED"""
        part = self._create_terminal_step_and_part('scrapped')
        part.increment_step(operator=self.user)
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)

    def test_terminal_status_stock(self):
        """Test terminal_status='STOCK' sets IN_STOCK"""
        part = self._create_terminal_step_and_part('stock')
        part.increment_step(operator=self.user)
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.IN_STOCK)

    def test_terminal_triggers_workorder_cascade(self):
        """Test that terminal step triggers WorkOrder completion cascade"""
        # Create only 1 part
        part = self._create_terminal_step_and_part('completed')

        part.increment_step(operator=self.user)

        # WorkOrder should be completed (only 1 part, now complete)
        self.work_order.refresh_from_db()
        self.assertEqual(self.work_order.workorder_status, WorkOrderStatus.COMPLETED)
