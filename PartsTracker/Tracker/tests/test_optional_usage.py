"""Optional BOM lines: usage % planning, the rate draw, and the "used?" question
(user ruling 2026-11-24; services/mes/optional_usage)."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from Tracker.tests.base import TenantContextMixin

User = get_user_model()


class _Fixture(TenantContextMixin, TestCase):
    """One step consuming an OPTIONAL seal kit, 1 per unit, on a work order of 8."""

    def setUp(self):
        super().setUp()
        from Tracker.models import (
            BOM, BOMLine, Material, Parts, PartTypes, Processes, ProcessStep, Steps, Tenant,
            WorkOrder, WorkOrderStatus,
        )
        self.tenant = Tenant.objects.create(name="OPT", slug="optional-usage", tier="PRO")
        self.set_tenant_context(self.tenant)
        self.operator = User.objects.create_user(
            username="opt-op", email="opt@c.test", password="x", tenant=self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Injector")
        self.process = Processes.objects.create(tenant=self.tenant, name="P", part_type=self.pt)
        self.step = Steps.objects.create(
            tenant=self.tenant, part_type=self.pt, name="Assemble", step_type="TASK")
        self.next = Steps.objects.create(
            tenant=self.tenant, part_type=self.pt, name="Test", step_type="TASK")
        ProcessStep.objects.create(process=self.process, step=self.step, order=1)
        ProcessStep.objects.create(process=self.process, step=self.next, order=2)
        self.seal = Material.objects.create(tenant=self.tenant, name="Seal Kit")
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, bom_type='ASSEMBLY',
                                 status='RELEASED', version=1)
        self.line = BOMLine.objects.create(
            tenant=self.tenant, bom=bom, material=self.seal, quantity=1, source='BUY',
            consumed_at_step=self.step, is_optional=True, usage_percent=Decimal("25"))
        self.wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id="WO-OPT", quantity=8, process=self.process,
            workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.parts = [Parts.objects.create(tenant=self.tenant, ERP_id=f"WO-OPT-{i}", part_type=self.pt,
                                           work_order=self.wo, step=self.step) for i in range(8)]

    def _stock(self, qty=100):
        from Tracker.models import MaterialLot
        return MaterialLot.objects.create(
            tenant=self.tenant, material=self.seal, lot_number=f"S-{qty}",
            quantity=Decimal(qty), quantity_remaining=Decimal(qty), unit_of_measure="EA",
            received_date=timezone.localdate(), received_by=self.operator, status="ACCEPTED")

    def _pass(self, part):
        """The unit leaves the step (its visit closed), and the step's material is drawn."""
        from Tracker.models import StepExecution
        from Tracker.services.mes.consumption import consume_for_step
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step,
                                     exited_at=timezone.now())
        return consume_for_step(part, self.step, self.operator)

    def _drawn(self):
        from django.db.models import Sum
        from Tracker.models import MaterialUsage
        return MaterialUsage.objects.filter(work_order=self.wo).aggregate(
            q=Sum('qty_consumed'))['q'] or Decimal(0)

    def _ask(self):
        """Put a "used?" question for the line on the step."""
        from Tracker.models import Substep
        return Substep.objects.create(
            tenant=self.tenant, step=self.step, title="Seals", order=1,
            body_blocks={"type": "doc", "content": [{"type": "optionalPartUsed", "attrs": {
                "node_id": "used-1", "label": "Seal kit used?", "required": True,
                "bom_line_id": str(self.line.id)}}]})

    def _answer(self, part, substep, used, quantity="1"):
        from Tracker.models import StepExecution, SubstepResponse
        execution = StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step,
                                                 exited_at=timezone.now())
        SubstepResponse.objects.create(
            tenant=self.tenant, step_execution=execution, substep=substep, node_id="used-1",
            kind="optional_part_used", responded_by=self.operator,
            value_json={"used": used, "quantity": quantity, "lots": []})


class PlanningCountsTheUsageShareTests(_Fixture):
    def test_requirements_count_quantity_times_usage(self):
        from Tracker.services.mes.requirements import sourcing_requirements
        rows = [r for r in sourcing_requirements(self.tenant)['source'] if r['material'] == "Seal Kit"]
        self.assertEqual(rows[0]['qty_short'], 2)          # 8 units x 1 x 25%

    def test_without_a_usage_percent_an_optional_line_is_still_left_out(self):
        from Tracker.services.mes.requirements import sourcing_requirements
        self.line.usage_percent = None
        self.line.save(update_fields=['usage_percent'])
        self.assertFalse(any(r['material'] == "Seal Kit"
                             for r in sourcing_requirements(self.tenant)['source']))

    def test_the_job_readout_shows_expected_beside_up_to(self):
        from Tracker.services.mes.requirements import work_order_material_requirements
        row = next(r for r in work_order_material_requirements(self.wo)['rows']
                   if r['component'] == "Seal Kit")
        self.assertEqual((row['quantity'], row['expected']), (8.0, 2.0))


class RateDrawTests(_Fixture):
    def test_the_running_total_is_exact_and_never_overdraws(self):
        """25% of 1 per unit, half up: after n units, round(n/4) drawn — 0,1,1,1,1,2,2,2."""
        self._stock()
        totals = []
        for n, part in enumerate(self.parts, start=1):
            self._pass(part)
            drawn = self._drawn()
            self.assertLessEqual(drawn, Decimal(n))         # never past n x qty
            totals.append(int(drawn))
        self.assertEqual(totals, [0, 1, 1, 1, 1, 2, 2, 2])

    def test_a_bulk_advance_of_units_with_no_step_execution_counts_and_draws(self):
        """Walk 2026-11-24 (WO-TRAIN-BOTTLE): two units moved in one bulk call, with no
        step execution at the step. The rate draw counted units from exited executions,
        read 0, and drew nothing; the call also reported 0 advanced. Now 2 advanced, and
        the 25% kit is drawn on the 2nd unit (half up: 0 then 1)."""
        from Tracker.models import Orders, StepExecution
        self._stock()
        order = Orders.objects.create(tenant=self.tenant, name="O-BULK")
        two = self.parts[:2]
        for p in two:
            p.order = order
            p.save(update_fields=["order"])
        self.assertFalse(StepExecution.objects.filter(part__in=two).exists())
        result = order.bulk_increment_parts_at_step(self.step.id, operator=self.operator)
        self.assertEqual(result, {"advanced": 2, "total": 2})
        self.assertEqual(self._drawn(), Decimal(1))

    def test_no_usage_percent_and_no_question_draws_nothing(self):
        self._stock()
        self.line.usage_percent = None
        self.line.save(update_fields=['usage_percent'])
        for part in self.parts:
            self._pass(part)
        self.assertEqual(self._drawn(), Decimal(0))


class UsedQuestionTests(_Fixture):
    def test_the_answer_replaces_the_rate_draw(self):
        """Asked on the step: units draw what they answered, not 25% — no double draw."""
        from Tracker.services.mes.consumption import consume_for_step
        self._stock()
        substep = self._ask()
        for i, part in enumerate(self.parts[:4]):
            self._answer(part, substep, used=(i == 0))     # one used, three not
            consume_for_step(part, self.step, self.operator)
        self.assertEqual(self._drawn(), Decimal(1))

    def test_not_used_draws_nothing(self):
        from Tracker.services.mes.consumption import consume_for_step
        self._stock()
        substep = self._ask()
        self._answer(self.parts[0], substep, used=False, quantity="0")
        consume_for_step(self.parts[0], self.step, self.operator)
        self.assertEqual(self._drawn(), Decimal(0))

    def test_an_unanswered_question_refuses_the_unit_leaving_the_step(self):
        """Refused even on a step with no gates configured: the question is required
        whatever the step's gate setup (the substep gate would refuse first otherwise)."""
        from Tracker.services.mes.parts import advance_part_step
        from Tracker.services.mes.step_gates import set_step_gates
        set_step_gates(self.step, [])
        self._ask()
        with self.assertRaisesMessage(ValueError, "Say whether Seal Kit was used"):
            advance_part_step(self.parts[0], operator=self.operator)
        self.parts[0].refresh_from_db()
        self.assertEqual(self.parts[0].step_id, self.step.id)

    def test_the_operators_complete_refuses_an_unanswered_unit(self):
        """Review 2026-12-01: Complete (try_advance_lot) gates, then advances with the
        gate skipped, so the question was never asked there — on a step with no gates
        the unit moved on unanswered and drew nothing. Now a release blocker."""
        from Tracker.models import StepExecution
        from Tracker.services.mes.advancement import try_advance_lot
        from Tracker.services.mes.step_gates import set_step_gates
        set_step_gates(self.step, [])
        self._ask()
        for p in self.parts:
            StepExecution.objects.create(tenant=self.tenant, part=p, step=self.step,
                                         status='IN_PROGRESS', assigned_to=self.operator)
        result = try_advance_lot(work_order_id=str(self.wo.id), step_id=str(self.step.id),
                                 tenant_id=str(self.tenant.id), operator=self.operator)
        self.assertEqual(result.status, 'blocked')
        self.assertIn("Say whether Seal Kit was used on WO-OPT-0",
                      result.blockers_by_part[str(self.parts[0].id)])
        self.parts[0].refresh_from_db()
        self.assertEqual(self.parts[0].step_id, self.step.id)

    def test_a_used_answer_is_bounded_by_the_line_quantity(self):
        from Tracker.services.mes.optional_usage import validate_answer
        substep = self._ask()
        with self.assertRaisesMessage(ValueError, "used is 1 to"):
            validate_answer(substep, "used-1", {"used": True, "quantity": "3"}, None)

    def test_a_used_question_only_goes_where_every_unit_answers(self):
        from Tracker.services.mes.optional_usage import substep_refusal
        body = self._ask().body_blocks
        self.assertIsNone(substep_refusal(body))
        self.assertIn("optional substep", substep_refusal(body, optional=True))
        self.assertIn("sampling rule", substep_refusal(body, sampled=True))
        self.assertIn("batch", substep_refusal(body, scope='batch'))
        self.assertIn("once per lot", substep_refusal(body, once_per_lot=True))
        self.assertIsNone(substep_refusal({"type": "doc", "content": []}, optional=True))


class CorrectionAndLotTests(_Fixture):
    """Review 2026-12-01: a voided answer is re-captured, and named lots are checked."""

    def setUp(self):
        super().setUp()
        from Tracker.models import StepExecution
        self.part = self.parts[0]
        self.substep = self._ask()
        self.execution = StepExecution.objects.create(
            tenant=self.tenant, part=self.part, step=self.step, status='IN_PROGRESS')

    def _record(self, cap):
        """Validate and store an answer, and complete its substep, as a submit does."""
        from Tracker.models import SubstepCompletion, SubstepResponse
        from Tracker.services.mes.optional_usage import validate_answer
        answer = validate_answer(self.substep, "used-1", cap, self.execution)
        SubstepResponse.objects.update_or_create(
            step_execution=self.execution, substep=self.substep, node_id="used-1",
            defaults={"tenant": self.tenant, "kind": "optional_part_used",
                      "responded_by": self.operator, "value_json": answer})
        # A re-capture retires the voided completion first (operator_capture).
        SubstepCompletion.objects.filter(step_execution=self.execution, is_voided=True,
                                         deleted_at__isnull=True).update(deleted_at=timezone.now())
        SubstepCompletion.objects.create(tenant=self.tenant, step_execution=self.execution,
                                         substep=self.substep, completed_by=self.operator)

    def test_after_a_void_the_corrected_answer_is_taken_and_drawn(self):
        from Tracker.models import SubstepCompletion
        from Tracker.services.mes.consumption import consume_for_step
        from Tracker.services.mes.optional_usage import answer_for, validate_answer
        self._stock()
        self._record({"used": False})
        with self.assertRaisesMessage(ValueError, "already answered"):
            validate_answer(self.substep, "used-1", {"used": True, "quantity": "1"},
                            self.execution)
        SubstepCompletion.objects.filter(step_execution=self.execution).update(is_voided=True)
        # Voided and not yet re-captured: the wrong answer no longer counts.
        self.assertIsNone(answer_for(self.part, self.step, "used-1", self.substep))
        self._record({"used": True, "quantity": "1"})
        consume_for_step(self.part, self.step, self.operator)
        self.assertEqual(self._drawn(), Decimal(1))

    def test_a_quarantined_lot_is_refused(self):
        lot = self._stock()
        lot.status = "QUARANTINE"
        lot.save(update_fields=["status"])
        with self.assertRaisesMessage(ValueError, f"Lot {lot.lot_number} is"):
            self._record({"used": True, "quantity": "1", "lots": [{"lot_id": str(lot.id)}]})

    def test_a_lot_of_another_item_is_refused_not_passed_over(self):
        from Tracker.models import Material, MaterialLot
        other = Material.objects.create(tenant=self.tenant, name="Gasket")
        lot = MaterialLot.objects.create(
            tenant=self.tenant, material=other, lot_number="G-1", quantity=5,
            quantity_remaining=5, unit_of_measure="EA", received_date=timezone.localdate(),
            received_by=self.operator, status="ACCEPTED")
        with self.assertRaisesMessage(ValueError, "Lot G-1 isn't Seal Kit"):
            self._record({"used": True, "quantity": "1", "lots": [{"lot_id": str(lot.id)}]})

    def test_the_named_lot_is_the_one_drawn(self):
        from Tracker.models import MaterialLot, MaterialUsage
        from Tracker.services.mes.consumption import consume_for_step
        self._stock(100)                                   # the older, FEFO's choice
        named = MaterialLot.objects.create(
            tenant=self.tenant, material=self.seal, lot_number="S-NAMED", quantity=5,
            quantity_remaining=5, unit_of_measure="EA", received_date=timezone.localdate(),
            received_by=self.operator, status="ACCEPTED")
        self._record({"used": True, "quantity": "1", "lots": [{"lot_id": str(named.id)}]})
        consume_for_step(self.part, self.step, self.operator)
        self.assertEqual(list(MaterialUsage.objects.filter(part=self.part)
                              .values_list("lot__lot_number", flat=True)), ["S-NAMED"])


class RateCountsOnlyItsOwnLineTests(_Fixture):
    def test_a_required_line_of_the_same_item_does_not_count_as_the_rate_draw(self):
        """Review 2026-12-01: the rate's "already drawn" summed every usage of the item at
        the step, so a required line of the same item there zeroed the optional draw."""
        from Tracker.models import BOMLine
        self._stock()
        BOMLine.objects.create(tenant=self.tenant, bom=self.line.bom, material=self.seal,
                               quantity=1, source='BUY', consumed_at_step=self.step)
        for part in self.parts[:4]:
            self._pass(part)
        self.assertEqual(self._drawn(), Decimal(5))       # 4 required + round(4 x 25%)
