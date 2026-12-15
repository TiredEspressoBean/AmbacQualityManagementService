"""Regression tests for the QuarantineDisposition -> Parts status cascade.

`QuarantineDisposition._update_part_status()` was dead code: a case mismatch
(lowercase state/type keys vs. the uppercase STATE_CHOICES / DISPOSITION_TYPES
values) made the guard always early-return, so choosing a disposition type
never moved the part. These tests lock in the fixed uppercase behavior so the
cascade can't silently regress.
"""
from Tracker.models import (
    Companies,
    Orders,
    OrdersStatus,
    Parts,
    PartsStatus,
    QuarantineDisposition,
    Tenant,
)
from Tracker.tests.base import TenantContextMixin, VectorTestCase
from Tracker.tests.base import make_disposition


class DispositionPartStatusCascadeTests(TenantContextMixin, VectorTestCase):
    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(
            name="Disp Cascade", slug="disp-cascade", tier="PRO"
        )
        self.set_tenant_context(self.tenant)
        self.company = Companies.objects.create(tenant=self.tenant, name="Acme")
        self.order = Orders.objects.create(
            tenant=self.tenant,
            name="ORD-DISP",
            company=self.company,
            order_status=OrdersStatus.IN_PROGRESS,
        )

    def _make_part(self, erp):
        return Parts.objects.create(
            tenant=self.tenant, ERP_id=erp, work_order=None, order=self.order,
        )

    def _disposition(self, part, disposition_type):
        # Creating with a disposition_type set auto-transitions OPEN ->
        # IN_PROGRESS in save(), which is what applies the decision to the part.
        return make_disposition(
            tenant=self.tenant,
            part=part,
            disposition_type=disposition_type,
            description="regression fixture",
        )

    def test_rework_moves_part_to_rework_needed_and_increments_counter(self):
        part = self._make_part("P-RW")
        self.assertEqual(part.part_status, PartsStatus.PENDING)
        self.assertEqual(part.total_rework_count, 0)

        self._disposition(part, "REWORK")

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.REWORK_NEEDED)
        self.assertEqual(part.total_rework_count, 1)

    def test_repair_moves_part_to_rework_needed_and_increments_counter(self):
        part = self._make_part("P-RP")
        self._disposition(part, "REPAIR")

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.REWORK_NEEDED)
        self.assertEqual(part.total_rework_count, 1)

    def test_scrap_moves_part_to_scrapped_without_incrementing_rework(self):
        part = self._make_part("P-SC")
        self._disposition(part, "SCRAP")

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)
        self.assertEqual(part.total_rework_count, 0)

    def test_scrap_and_return_end_the_visit_the_part_was_on(self):
        """A scrapped part's step must not read "In Progress" forever on the traveler;
        a use-as-is part is still mid-step, so its visit stays open."""
        from Tracker.models import PartTypes, StepExecution, Steps
        pt = PartTypes.objects.create(tenant=self.tenant, name="Body")
        step = Steps.objects.create(tenant=self.tenant, name="Machining", part_type=pt)
        for erp, decision, ended in (("P-SCX", "SCRAP", True), ("P-RTX", "RETURN_TO_SUPPLIER", True),
                                     ("P-UAX", "USE_AS_IS", False)):
            part = self._make_part(erp)
            Parts.objects.filter(pk=part.pk).update(step=step, part_type=pt, part_status="QUARANTINED")
            ex = StepExecution.objects.create(tenant=self.tenant, part=part, step=step,
                                              visit_number=1, status="IN_PROGRESS")
            self._disposition(part, decision)
            ex.refresh_from_db()
            self.assertEqual((ex.status, ex.exited_at is not None),
                             ("CANCELLED", True) if ended else ("IN_PROGRESS", False), decision)

    def test_use_as_is_puts_the_part_back_to_work(self):
        # Not READY_FOR_NEXT_STEP: that means "staged for its batch".
        part = self._make_part("P-UAI")
        self._disposition(part, "USE_AS_IS")

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.IN_PROGRESS)

    def test_return_to_supplier_cancels_part(self):
        part = self._make_part("P-RTS")
        self._disposition(part, "RETURN_TO_SUPPLIER")

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.CANCELLED)

    def test_open_disposition_without_type_does_not_change_part(self):
        """Guard: an OPEN disposition with no type set must not touch the part."""
        part = self._make_part("P-OPEN")
        make_disposition(
            tenant=self.tenant,
            part=part,
            description="open, no disposition type yet",
        )

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.PENDING)
        self.assertEqual(part.total_rework_count, 0)

    def test_close_after_rework_does_not_re_increment_or_regress(self):
        """Closing a REWORK disposition must NOT re-fire the cascade: no double
        rework count, and a part that moved on independently is not regressed.
        The decision applies on type-set, not on close."""
        part = self._make_part("P-CLOSE")
        disp = self._disposition(part, "REWORK")
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.REWORK_NEEDED)
        self.assertEqual(part.total_rework_count, 1)

        # The part moves on independently (e.g. operator picks up the rework).
        part.part_status = PartsStatus.IN_PROGRESS
        part.save(update_fields=["part_status"])

        # Closing the disposition (state change only, type unchanged) must not
        # touch the part again.
        disp.current_state = "CLOSED"
        disp.save()

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.IN_PROGRESS)  # not regressed
        self.assertEqual(part.total_rework_count, 1)  # not re-incremented

    def test_rework_disposition_does_not_regress_part_that_has_moved_on(self):
        """QMS design intent: a REWORK/REPAIR disposition is a *documented
        decision*, not a routing action. It cascades REWORK_NEEDED only when
        the part is still held awaiting a decision (QUARANTINED or the
        initial PENDING). Once the part has moved past that point —
        AWAITING_QA at visit N, IN_PROGRESS at a step, REWORK_IN_PROGRESS,
        terminal — the disposition is a paper record and the cascade must
        not drag the part backwards.
        """
        part = self._make_part("P-MOVED-ON")
        part.part_status = PartsStatus.AWAITING_QA  # already reworked; on visit 2
        part.save(update_fields=["part_status"])

        # Paper backfill: a REWORK NCR is opened after the fact and closed
        # once the rework has already been done and re-inspected.
        make_disposition(
            tenant=self.tenant, part=part,
            disposition_type="REWORK", current_state="CLOSED",
            description="paper record of already-completed rework arc",
        )

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.AWAITING_QA)  # NOT regressed
        self.assertEqual(part.total_rework_count, 0)  # no phantom increment

    def test_repair_disposition_also_does_not_regress_moved_part(self):
        """REPAIR (loop-back, same as REWORK) obeys the same guard."""
        part = self._make_part("P-MOVED-REP")
        part.part_status = PartsStatus.IN_PROGRESS
        part.save(update_fields=["part_status"])

        make_disposition(
            tenant=self.tenant, part=part,
            disposition_type="REPAIR", current_state="CLOSED",
            description="repair authorized and completed",
        )

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.IN_PROGRESS)
        self.assertEqual(part.total_rework_count, 0)

    def test_scrap_still_cascades_regardless_of_part_state(self):
        """Terminal decisions must still cascade even if the part isn't at
        QUARANTINED — the guard is only for loop-back types. Closing a
        disposition as SCRAP IS the terminal decision."""
        part = self._make_part("P-CLOSED-SCR")
        part.part_status = PartsStatus.AWAITING_QA
        part.save(update_fields=["part_status"])

        make_disposition(
            tenant=self.tenant, part=part,
            disposition_type="SCRAP", current_state="CLOSED",
            description="scrapped despite the part being on the bench",
        )

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)

    def test_rework_on_quarantined_part_still_routes_it(self):
        """The core happy path: a QUARANTINED part with a REWORK decision
        still routes to REWORK_NEEDED. The guard is scoped to already-moved
        parts, not the primary case."""
        part = self._make_part("P-QUAR-REW")
        part.part_status = PartsStatus.QUARANTINED
        part.save(update_fields=["part_status"])

        self._disposition(part, "REWORK")  # OPEN → IN_PROGRESS → cascade

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.REWORK_NEEDED)
        self.assertEqual(part.total_rework_count, 1)

    def test_type_correction_applies_the_new_decision(self):
        """Changing the disposition_type (e.g. REWORK -> SCRAP) re-applies to the part."""
        part = self._make_part("P-CORRECT")
        disp = self._disposition(part, "REWORK")
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.REWORK_NEEDED)

        disp.disposition_type = "SCRAP"
        disp.save()

        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)

    def test_close_service_completes_in_progress_disposition(self):
        """0c: complete_disposition_resolution closes an IN_PROGRESS disposition
        instead of raising on the (previously lowercase-buggy) blocker check."""
        from django.contrib.auth import get_user_model
        from Tracker.services.qms.disposition import complete_disposition_resolution

        part = self._make_part("P-COMPLETE")
        # MINOR severity → no containment requirement, so this stays focused on
        # the close service (containment gating is covered separately, 2f).
        disp = make_disposition(
            tenant=self.tenant, part=part, disposition_type="USE_AS_IS",
            severity="MINOR", description="close-service test",
        )
        self.assertEqual(disp.current_state, "IN_PROGRESS")

        User = get_user_model()
        user = User.objects.create_user(
            username="qa-close", email="qa@close.test", password="x", tenant=self.tenant,
        )
        complete_disposition_resolution(disp, user)

        disp.refresh_from_db()
        self.assertEqual(disp.current_state, "CLOSED")
        self.assertTrue(disp.resolution_completed)

    # ----- 2a: terminal-dominant precedence -----

    def test_scrap_dominates_later_rework_cannot_un_scrap(self):
        """2a: once SCRAP sets the part terminal, a later (less-severe) REWORK
        disposition must NOT pull it back to REWORK_NEEDED."""
        part = self._make_part("P-PRECEDENCE")
        self._disposition(part, "SCRAP")
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)

        # A second disposition (a distinct defect) decides REWORK — must not regress.
        self._disposition(part, "REWORK")
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)
        self.assertEqual(part.total_rework_count, 0)  # never entered rework

    def test_scrap_dominates_a_use_as_is_part(self):
        """2a: SCRAP (terminal) applies over a part a USE_AS_IS disposition put back to work."""
        part = self._make_part("P-SCRAP-WINS")
        self._disposition(part, "USE_AS_IS")
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.IN_PROGRESS)

        self._disposition(part, "SCRAP")
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)

    # ----- 2f: containment gate (Level 1) -----

    def test_major_disposition_needs_containment_to_close(self):
        """2f: a CRITICAL/MAJOR disposition can't complete until a containment
        action is recorded; once it is, it closes."""
        from django.contrib.auth import get_user_model
        from Tracker.services.qms.disposition import complete_disposition_resolution

        part = self._make_part("P-CONTAIN")
        disp = make_disposition(
            tenant=self.tenant, part=part, disposition_type="USE_AS_IS",
            severity="MAJOR", description="major, no containment yet",
        )
        User = get_user_model()
        user = User.objects.create_user(
            username="qa-contain", email="qa@contain.test", password="x", tenant=self.tenant,
        )

        with self.assertRaises(ValueError):
            complete_disposition_resolution(disp, user)
        disp.refresh_from_db()
        self.assertEqual(disp.current_state, "IN_PROGRESS")  # blocked, not closed

        disp.ncr.containment_action = "Quarantined sibling lot LOT-42 and re-inspected the run."
        disp.ncr.save(update_fields=["containment_action"])
        complete_disposition_resolution(disp, user)

        disp.refresh_from_db()
        self.assertEqual(disp.current_state, "CLOSED")


class CorePartDispositionTests(TenantContextMixin, VectorTestCase):
    """A core IS a part, and its part status is derived from its reman stage — so a
    disposition on a core's part must move the STAGE, not write the status around it."""

    def setUp(self):
        super().setUp()
        from datetime import date
        from Tracker.models import PartTypes
        from Tracker.services.reman.core_part import create_core

        self.tenant = Tenant.objects.create(name="Disp Core", slug="disp-core", tier="PRO")
        self.set_tenant_context(self.tenant)
        from Tracker.models import User
        core_type = PartTypes.objects.create(tenant=self.tenant, name="Injector core")
        receiver = User.objects.create_user(
            username="core-receiver", email="recv@test.com", password="x", tenant=self.tenant)
        self.core = create_core(
            tenant=self.tenant, core_type=core_type, received_date=date.today(),
            received_by=receiver,
            condition_grade='B', status='IN_DISASSEMBLY',
        )

    def _disposition(self, disposition_type):
        return make_disposition(
            tenant=self.tenant, part=self.core.part,
            disposition_type=disposition_type, description="core fixture",
        )

    def test_scrap_scraps_the_core_not_just_its_part(self):
        self._disposition("SCRAP")
        self.core.refresh_from_db()
        self.core.part.refresh_from_db()
        self.assertEqual(self.core.status, 'SCRAPPED')
        self.assertEqual(self.core.part.part_status, PartsStatus.SCRAPPED)
        # Scrapped as a nonconformance, its NCR linked (batch 34b).
        self.assertIn("disposition", self.core.scrap_note)
        self.assertEqual(self.core.scrap_reason_category, 'NONCONFORMANCE')
        self.assertIsNotNone(self.core.scrap_ncr_id)

    def test_a_dismantled_part_is_not_revived_by_use_as_is(self):
        Parts.objects.filter(pk=self.core.part_id).update(part_status=PartsStatus.DISMANTLED)
        self._disposition("USE_AS_IS")
        self.core.part.refresh_from_db()
        self.assertEqual(self.core.part.part_status, PartsStatus.DISMANTLED)


class ShippedUnitDispositionTests(TenantContextMixin, VectorTestCase):
    """A shipped unit is at the customer (2026-10-07). Scrap or return-to-supplier
    used to outrank SHIPPED in the cascade's terminal precedence and rewrite it, so
    the record said a unit that left had been scrapped here."""

    def setUp(self):
        super().setUp()
        from Tracker.models import CustomerShipment
        self.tenant = Tenant.objects.create(name="Shipped Disp", slug="shipped-disp", tier="PRO")
        self.set_tenant_context(self.tenant)
        company = Companies.objects.create(tenant=self.tenant, name="Acme")
        order = Orders.objects.create(tenant=self.tenant, name="ORD-SHIP", company=company,
                                      order_status=OrdersStatus.IN_PROGRESS)
        self.shipment = CustomerShipment.objects.create(tenant=self.tenant, customer=company)
        self.part = Parts.objects.create(tenant=self.tenant, ERP_id="P-SHIP", work_order=None, order=order)
        Parts.objects.filter(pk=self.part.pk).update(part_status=PartsStatus.SHIPPED,
                                                     customer_shipment=self.shipment)

    def test_deciding_scrap_or_return_on_a_shipped_unit_is_refused(self):
        from Tracker.services.qms.disposition import decide_disposition
        for kind in ("SCRAP", "RETURN_TO_SUPPLIER"):
            d = make_disposition(tenant=self.tenant, part=self.part, description="field find")
            with self.assertRaisesRegex(ValueError, f"already shipped on {self.shipment.shipment_number}"):
                decide_disposition(d, disposition_type=kind, authorized_by=None)
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, PartsStatus.SHIPPED)

    def test_the_save_cascade_leaves_a_shipped_unit_shipped(self):
        make_disposition(tenant=self.tenant, part=self.part,
                                             disposition_type="SCRAP", description="seeded")
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, PartsStatus.SHIPPED)
