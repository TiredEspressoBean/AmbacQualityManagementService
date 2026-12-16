"""Quality hunt part 1, round 6 — 2026-12-16 (batch 45). Each test failed on the code
before its change (batch 44's, 117320b2), except the migration's own check.

The correction path inferred what a decision did from where the part was; it now reads
the decision's effect record and undoes exactly that.
"""
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from Tracker.models import PartsStatus, QuarantineDisposition, WorkOrder
from Tracker.tests.base import make_disposition
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep
from Tracker.tests.test_quality_hunt2r4_1215 import _Lots


def _as_qa(user):
    return mock.patch.object(user, "has_tenant_perm", return_value=True)


class _Held(_AtAStep):

    def _held(self, sn="P-45", before=PartsStatus.IN_PROGRESS):
        from Tracker.models import Parts
        part = self._part(sn, PartsStatus.QUARANTINED)
        Parts.objects.filter(pk=part.pk).update(status_before_quarantine=before)
        part.refresh_from_db()
        return part

    def _correct(self, d, kind, reason="Wrong entry", **kw):
        from Tracker.services.qms.disposition import correct_decision
        d.refresh_from_db()
        if kind in ("USE_AS_IS", "REPAIR"):
            kw.setdefault("customer_approval", {"reference": "C-45"})
        with _as_qa(self.user_a):
            return correct_decision(d, disposition_type=kind, user=self.user_a, reason=reason, **kw)


# --- A: the effect record --------------------------------------------------------------------

class EffectRecordTests(_Held):

    def test_a_scrap_recorded_on_an_already_scrapped_part_corrects_as_a_record(self):
        # NO_EFFECT: the correction never revives a part the decision didn't end.
        from Tracker.services.qms.disposition import decide_disposition
        part = self._part("P-NE", PartsStatus.SCRAPPED)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step, held=False)
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user_a)
        self._correct(d, "USE_AS_IS")
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)

    def test_a_done_rework_isnt_re_decided_in_place(self):
        # Reworked and back at the step that raised it, failed again: held there as if
        # waiting, but the decision was carried out.
        from Tracker.models import Parts
        from Tracker.services.qms.disposition import decide_disposition
        part = self._held()
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="REWORK", authorized_by=self.user_a)
        Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.QUARANTINED)
        d.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "carried out"):
            decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                               customer_approval={"reference": "C-45"})

    def test_a_correction_refuses_a_part_moved_on_from_where_the_decision_left_it(self):
        from Tracker.models import Parts
        from Tracker.services.qms.disposition import decide_disposition
        part = self._held()
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="REWORK", authorized_by=self.user_a)
        Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.COMPLETED)
        with self.assertRaisesMessage(ValueError, "Something has happened to it since"):
            self._correct(d, "USE_AS_IS")


# --- B and D: a unit back at work on a closed order reopens it ---------------------------------

class ClosedOrderTests(_Held):

    def test_a_correction_on_an_order_another_unit_closed_reopens_it(self):            # B
        from Tracker.services.qms.disposition import decide_disposition
        part = self._held()
        other = self._part("P-OTHER", PartsStatus.COMPLETED)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user_a)
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status="COMPLETED", auto_closed_by=other)
        self._correct(d, "USE_AS_IS")
        self.assertEqual(WorkOrder.objects.get(pk=self.wo.pk).workorder_status, "IN_PROGRESS")

    def test_rework_of_a_stock_unit_reopens_its_order(self):                           # D
        from Tracker.services.qms.disposition import decide_disposition
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status="COMPLETED")
        part = self._held(before=PartsStatus.IN_STOCK)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="REWORK", authorized_by=self.user_a)
        self.assertEqual(WorkOrder.objects.get(pk=self.wo.pk).workorder_status, "IN_PROGRESS")

    def test_a_stock_units_rework_corrected_goes_back_to_stock_order_closed_again(self):
        from Tracker.services.qms.disposition import decide_disposition
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status="COMPLETED")
        part = self._held(before=PartsStatus.IN_STOCK)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="REWORK", authorized_by=self.user_a)
        self._correct(d, "USE_AS_IS")
        part.refresh_from_db()
        self.assertEqual((part.part_status, part.total_rework_count), (PartsStatus.IN_STOCK, 0))
        self.assertEqual(WorkOrder.objects.get(pk=self.wo.pk).workorder_status, "COMPLETED")


from Tracker.tests.test_shop_floor_1208 import _Shop  # noqa: E402


class ShortClosedReopenTests(_Shop):
    """B on a short-closed order: reopened the way a mistaken short-close is — the
    quantity it gave back to its line is taken back, so the shortfall isn't planned twice."""

    slug = "b45-sc"

    def test_a_correction_reopening_a_short_closed_order_doesnt_double_the_line(self):
        from datetime import date, timedelta
        from Tracker.models import OrderLine, Orders
        from Tracker.services.mes.work_order import short_close_work_order
        from Tracker.services.qms.disposition import correct_decision, decide_disposition
        work = self._step("Work", 1)
        order = Orders.objects.create(tenant=self.tenant, name="ORD-B45", order_status="PENDING")
        line = OrderLine.objects.create(tenant=self.tenant, order=order, line_number=1,
                                        part_type=self.pt, quantity=10,
                                        due_date=date.today() + timedelta(days=30))
        wo = self._wo(n=10, target_good_quantity=10, order_line=line, related_order=order)
        for i in range(8):
            self._part(wo, f"B-{i}", work, status=PartsStatus.COMPLETED, visit=False)
        held = self._part(wo, "B-8", work, status=PartsStatus.QUARANTINED)
        last = self._part(wo, "B-9", work)
        d = make_disposition(tenant=self.tenant, part=held, step=work, severity="MINOR")
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user)
        short_close_work_order(wo, reason="customer cut the order", user=self.user,
                               dispositions={str(last.id): {"action": "SCRAP"}},
                               return_shortfall=True)
        wo.refresh_from_db()
        self.assertGreater(wo.short_close_returned_quantity, 0)   # the close gave some back
        with _as_qa(self.user):
            correct_decision(QuarantineDisposition.objects.get(pk=d.pk), disposition_type="USE_AS_IS",
                             user=self.user, reason="Wrong unit", customer_approval={"reference": "C-45"})
        wo.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual((wo.workorder_status, wo.short_closed, wo.short_close_returned_quantity),
                         ("IN_PROGRESS", False, 0))
        self.assertEqual(line.remaining_quantity, 0)

    def test_correcting_back_restores_the_order_and_line_exactly(self):
        # One reopen/restore pair (batch 46 addendum): reopened by a correction, closed
        # again as it was by correcting back.
        from Tracker.services.qms.disposition import correct_decision
        wo, line, order, d = self._short_closed_with_a_scrap()
        before = (wo.workorder_status, wo.short_closed, wo.short_close_returned_quantity,
                  order.order_status, line.remaining_quantity)
        with _as_qa(self.user):
            correct_decision(QuarantineDisposition.objects.get(pk=d.pk), disposition_type="USE_AS_IS",
                             user=self.user, reason="Wrong unit", customer_approval={"reference": "C-45"})
            correct_decision(QuarantineDisposition.objects.get(pk=d.pk), disposition_type="SCRAP",
                             user=self.user, reason="It was the right unit after all")
        wo.refresh_from_db()
        order.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual((wo.workorder_status, wo.short_closed, wo.short_close_returned_quantity,
                          order.order_status, line.remaining_quantity), before)

    def _short_closed_with_a_scrap(self):
        from datetime import date, timedelta
        from Tracker.models import OrderLine, Orders
        from Tracker.services.mes.work_order import short_close_work_order
        from Tracker.services.qms.disposition import decide_disposition
        work = self._step("Work", 1)
        order = Orders.objects.create(tenant=self.tenant, name="ORD-B46", order_status="PENDING")
        line = OrderLine.objects.create(tenant=self.tenant, order=order, line_number=1,
                                        part_type=self.pt, quantity=10,
                                        due_date=date.today() + timedelta(days=30))
        wo = self._wo(n=10, target_good_quantity=10, order_line=line, related_order=order)
        for i in range(8):
            self._part(wo, f"R-{i}", work, status=PartsStatus.COMPLETED, visit=False)
        held = self._part(wo, "R-8", work, status=PartsStatus.QUARANTINED)
        last = self._part(wo, "R-9", work)
        d = make_disposition(tenant=self.tenant, part=held, step=work, severity="MINOR")
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user)
        short_close_work_order(wo, reason="customer cut the order", user=self.user,
                               dispositions={str(last.id): {"action": "SCRAP"}},
                               return_shortfall=True)
        for x in (wo, order, line):
            x.refresh_from_db()
        return wo, line, order, d


# --- C: an undone rework doesn't close by hand ------------------------------------------------

class UndoneReworkCloseTests(_Held):

    def test_closing_an_undone_rework_is_refused_and_not_offered(self):
        from Tracker.services.qms.disposition import complete_disposition_resolution, decide_disposition
        from Tracker.services.qms.ncr import todo
        part = self._held()
        # Minor: no containment needed, so nothing else stops the close.
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step, severity="MINOR")
        decide_disposition(d, disposition_type="REWORK", authorized_by=self.user_a)
        d.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "closes itself"):
            complete_disposition_resolution(d, self.user_a)
        self.assertEqual(todo(d.ncr)['decided_to_close'], 0)

    def test_close_decided_doesnt_close_an_undone_rework(self):
        from Tracker.services.qms.disposition import decide_disposition
        from Tracker.services.qms.ncr import close_decided
        part = self._held()
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step, severity="MINOR")
        decide_disposition(d, disposition_type="REWORK", authorized_by=self.user_a)
        with self.assertRaisesMessage(ValueError, "closes itself"):
            close_decided(d.ncr, self.user_a)
        d.refresh_from_db()
        self.assertNotEqual(d.current_state, "CLOSED")


# --- E3: a closed part decision is reopened first ----------------------------------------------

class ClosedCorrectionTests(_Held):

    def test_a_closed_part_decision_says_reopen_it_first(self):
        from Tracker.services.qms.disposition import decide_disposition
        part = self._held()
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user_a)
        QuarantineDisposition.objects.filter(pk=d.pk).update(current_state="CLOSED")
        with self.assertRaisesMessage(ValueError, "reopen it first"):
            self._correct(d, "USE_AS_IS")


# --- E1: a lot correction carries the whole delivery -------------------------------------------

class LotDeliveryCorrectionTests(_Lots):

    def _decide(self, head, kind):
        from Tracker.services.qms.disposition import decide_disposition
        d = make_disposition(tenant=self.tenant, material_lot=head, quantity=Decimal(100),
                             severity="MINOR")
        kw = {"customer_approval": {"reference": "C-45"}} if kind == "USE_AS_IS" else {}
        return decide_disposition(d, disposition_type=kind, authorized_by=self.user, **kw)

    def test_a_scrapped_delivery_corrected_puts_each_piece_back(self):
        from Tracker.services.qms.disposition import correct_decision
        head, piece = self._delivery()
        d = self._decide(head, "SCRAP")
        correct_decision(d, disposition_type="RETURN_TO_SUPPLIER", user=self.user,
                         reason="Vendor takes it back")
        head.refresh_from_db()
        piece.refresh_from_db()
        self.assertEqual((head.status, head.quantity_remaining), ("REJECTED", Decimal(90)))
        self.assertEqual((piece.status, piece.quantity_remaining), ("REJECTED", Decimal(10)))

    def test_an_accepted_delivery_with_a_moved_piece_corrects(self):
        from Tracker.services.qms.disposition import correct_decision
        head, piece = self._delivery()
        d = self._decide(head, "USE_AS_IS")
        correct_decision(d, disposition_type="SCRAP", user=self.user, reason="Concession withdrawn")
        piece.refresh_from_db()
        self.assertEqual((piece.status, piece.quantity_remaining), ("SCRAPPED", Decimal(0)))


# --- E2: the FPI never picks an ended part ---------------------------------------------------

class FpiEndedPartTests(_AtAStep):

    def test_a_scrapped_part_at_the_step_isnt_the_first_piece(self):
        from Tracker.services.qms.fpi import _first_piece_in
        scrapped = self._part("P-SCR", PartsStatus.SCRAPPED)
        ctx = SimpleNamespace(scope="PER_WORK_ORDER", equipment_id=None)
        self.assertIsNone(_first_piece_in(self.wo, self.step, ctx, prefer=scrapped))


# --- E4: decided_outcome reads the worst decision ----------------------------------------------

class DecidedOutcomeTests(_Held):

    def test_a_newer_use_as_is_doesnt_outrank_a_rework_at_the_step(self):
        from Tracker.services.qms.nonconformance import decided_outcome
        part = self._held()
        rework = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        QuarantineDisposition.objects.filter(pk=rework.pk).update(disposition_type="REWORK")
        later = make_disposition(tenant=self.tenant_a, part=part, step=self.step, ncr=rework.ncr)
        QuarantineDisposition.objects.filter(pk=later.pk).update(disposition_type="USE_AS_IS")
        self.assertEqual(decided_outcome(part, self.step), "FAIL")


# --- The migration: ended_from_status carried into the effect --------------------------------

class EffectMigrationTests(_AtAStep):

    def test_a_decided_ending_keeps_its_status_through_the_migration(self):
        import importlib
        effect_for = importlib.import_module("Tracker.migrations.0369_disposition_effect").effect_for
        part = SimpleNamespace(step_id=self.step.pk, part_status=PartsStatus.SCRAPPED,
                               status_before_quarantine="")
        ended = SimpleNamespace(ended_from_status=PartsStatus.IN_STOCK, disposition_type="SCRAP",
                                step_id=self.step.pk)
        self.assertEqual((effect_for(ended, part)['kind'], effect_for(ended, part)['from_status']),
                         ("ENDED", PartsStatus.IN_STOCK))
        held = SimpleNamespace(ended_from_status="", disposition_type="REWORK", step_id=self.step.pk)
        waiting = SimpleNamespace(step_id=self.step.pk, part_status=PartsStatus.QUARANTINED,
                                  status_before_quarantine="")
        self.assertIsNone(effect_for(held, waiting))


from django.test import TransactionTestCase  # noqa: E402


class EffectMigrationRunTests(TransactionTestCase):
    """The migration itself, on a row that has ended_from_status (0367, in production):
    back to 0368, the column set, forward again — the value is in the effect."""

    def test_ended_from_status_is_carried_into_the_effect(self):
        import uuid
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from Tracker.models import Parts, PartTypes, Tenant
        from Tracker.utils.tenant_context import tenant_context
        tenant = Tenant.objects.create(name="Mig", slug=f"mig-{uuid.uuid4().hex[:8]}", tier="PRO")
        with tenant_context(tenant):
            pt = PartTypes.objects.create(tenant=tenant, name="Body")
            part = Parts.objects.create(tenant=tenant, ERP_id="P-MIG", part_type=pt,
                                        part_status=PartsStatus.SCRAPPED)
            d = make_disposition(tenant=tenant, part=part, held=False)
        QuarantineDisposition.unscoped.filter(pk=d.pk).update(disposition_type="SCRAP")
        before = [("Tracker", "0368_pco_approved_diff")]
        try:
            MigrationExecutor(connection).migrate(before)
            with connection.cursor() as c:
                c.execute('UPDATE "Tracker_quarantinedisposition" SET ended_from_status = %s WHERE id = %s',
                          [PartsStatus.IN_STOCK, d.pk])
        finally:
            # Forward to the latest, not to 0369: later migrations would be left unapplied.
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes())
        effect = QuarantineDisposition.unscoped.filter(pk=d.pk).values_list("effect", flat=True).get()
        self.assertEqual((effect["kind"], effect["from_status"]), ("ENDED", PartsStatus.IN_STOCK))
