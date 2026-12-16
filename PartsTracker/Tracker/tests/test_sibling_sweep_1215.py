"""Sibling sweeps 12/15 — batch 39 fixes. Each test failed on the code before its fix.
(The lints are in test_sibling_sweep_lints_1215.py.)

1: a component of a unit its order requires destroyed isn't accepted to stock.
2: a part's latest quality status is its latest LIVE report.
3: the receiving record prints the count the verdict read.
4: the ERP receipts sheet reads a lot held after acceptance as accepted.
5: a done repair doesn't need approval in the rebuild plan.
6: a unit its customer released isn't on the shipping board.
8: a granted supplier qualification's scope and expiry don't change by PATCH; it isn't deleted.
9: deleting a DRAFT process takes it off the line.
10: a released unit's customer answer isn't corrected.
11: life limits transfer through live links only; a lot's hold notices are per hold.
Severity floor: a combined NCR keeps a hand-set severity while its description follows
the records.
"""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError
from django.utils import timezone

from Tracker.models import PartsStatus, QualityReports
from Tracker.tests.test_core_release_scrap_1215 import _Fixture as _CoreFixture
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep
from Tracker.tests.test_receiving_review_1001 import _Fixture as _ReviewFixture


# --- 1, 5, 6, 10, 11 (life): on a reman unit ---------------------------------------------------

class RemanSiblingTests(_CoreFixture):

    def test_a_component_of_a_destroy_order_unit_isnt_accepted(self):                 # 1
        from Tracker.models import HarvestedComponent, Orders, Parts
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        order = Orders.objects.create(tenant=self.tenant_a, name='Destroy order',
                                      destroy_unreturned_units=True)
        Parts.objects.filter(pk=self.core.part_id).update(order=order)
        self.core.part.refresh_from_db()
        hc = HarvestedComponent.objects.create(tenant=self.tenant_a, core=self.core,
                                               component_type=self.nozzle, condition_grade='A',
                                               disassembled_by=self.user_a)
        with self.assertRaises(ValueError):
            accept_component_to_inventory(hc, self.user_a, transfer_life=False)
        from Tracker.services.reman.harvested_component import accept_refusal
        self.assertIsNotNone(accept_refusal(hc))   # the page's Accept reads the same rule

    def test_a_done_repair_doesnt_need_approval_in_the_plan(self):                    # 5
        from Tracker.models import Parts, StepExecution
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        from Tracker.services.reman.scope import resolve_scope
        self._grade('C')
        StepExecution.objects.create(tenant=self.tenant_a, part=self.core.part,
                                     step=self.steps['Hone'], visit_number=1, status='COMPLETED')
        Parts.objects.filter(pk=self.core.part_id).update(step=self.steps['Assemble'])
        self.core.part.refresh_from_db()
        [hone] = [r for r in resolve_scope(self.core, resolve_rebuild_plan(self.core).slots)
                  .expected_repairs if r.code == 'NZL-RECON']
        self.assertFalse(hone.needs_approval)

    def test_a_released_unit_isnt_on_the_shipping_board(self):                         # 6
        from Tracker.services.mes.shipping import _ready_parts
        core = self._declined()
        self._release(core)
        self.assertNotIn(core.part_id, {p.pk for p in _ready_parts(self.tenant_a)})

    def test_a_released_units_answer_isnt_corrected(self):                             # 10
        from Tracker.models import Core
        from Tracker.services.reman.release import correct_authorisation
        core = self._declined()
        Core.objects.filter(pk=core.pk).update(authorisation_answered_at=timezone.now())
        core.refresh_from_db()
        self._release(core)
        core.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, "released"):
            correct_authorisation(core, True, self.user_a, "Called back: yes")

    def test_a_removed_life_limit_link_doesnt_transfer(self):                          # 11
        from Tracker.models import HarvestedComponent, LifeLimitDefinition, LifeTracking, PartTypeLifeLimit
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        cycles = LifeLimitDefinition.objects.create(tenant=self.tenant_a, name="Cycles",
                                                    unit="cycles", unit_label="Cycles",
                                                    is_calendar_based=False, hard_limit=Decimal(1000))
        PartTypeLifeLimit.objects.create(tenant=self.tenant_a, part_type=self.nozzle,
                                         definition=cycles, archived=True)
        LifeTracking.for_object(self.core, cycles, accumulated=Decimal(10),
                                source=LifeTracking.Source.CUSTOMER)
        hc = HarvestedComponent.objects.create(tenant=self.tenant_a, core=self.core,
                                               component_type=self.nozzle, condition_grade='A',
                                               disassembled_by=self.user_a)
        part = accept_component_to_inventory(hc, self.user_a, transfer_life=True)
        self.assertFalse(LifeTracking.objects.for_object(part).exists())


# --- 2: the latest live report ----------------------------------------------------------------

class LatestLiveReportTests(_AtAStep):

    def test_a_superseded_report_isnt_the_parts_latest_status(self):                   # 2
        part = self._part("P-2", PartsStatus.IN_PROGRESS)
        QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step, status='PENDING')
        QualityReports.objects.filter(part=part).update(status='PASS')  # tenant-safe: fixture
        later = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                              status='PENDING')
        QualityReports.objects.filter(pk=later.pk).update(  # tenant-safe: fixture
            status='FAIL', superseded_at=timezone.now())
        self.assertEqual(part.get_latest_quality_status(), 'PASS')
        self.assertEqual(list(QualityReports.objects.live().filter(part=part)
                              .values_list('status', flat=True)), ['PASS'])


# --- 4, 8, 9: lots, qualifications, processes --------------------------------------------------

class ReviewSiblingTests(_ReviewFixture):

    def test_a_lot_held_after_acceptance_reads_accepted_on_the_receipts_sheet(self):   # 4
        from Tracker.services.mes.receipt_export import receipt_rows
        self._lot("H-1", status="QUARANTINE", erp_po_number="4600", erp_po_line="10",
                  hold_reason="HELD_BY_QA", hold_reasons=["HELD_BY_QA"], held_from="ACCEPTED")
        [row] = receipt_rows(self.tenant, date.today(), date.today(), with_po_only=True)
        self.assertEqual((row["Accepted"], row["Awaiting Decision"]), (Decimal(100), Decimal(0)))

    def test_a_granted_qualification_is_changed_by_its_actions_only(self):            # 8
        from Tracker.models import SupplierQualification
        sq = SupplierQualification.objects.create(
            tenant=self.tenant, supplier=self.acme, status='APPROVED',
            effective_date=date.today(), expiry_date=date.today() + timedelta(days=365))
        resp = self.client.patch(f"/api/SupplierQualifications/{sq.id}/",
                                 {"expiry_date": str(date.today() + timedelta(days=3650))},
                                 format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        resp = self.client.delete(f"/api/SupplierQualifications/{sq.id}/")
        self.assertEqual(resp.status_code, 400, resp.content)
        sq.refresh_from_db()
        self.assertFalse(sq.archived)

    def test_deleting_a_draft_process_takes_it_off_the_line(self):                     # 9
        from Tracker.models import PartTypes, Processes
        pt = PartTypes.objects.create(tenant=self.tenant, name="Pump")
        draft = Processes.objects.create(tenant=self.tenant, name="Pump build", part_type=pt,
                                         status='DRAFT')
        resp = self.client.delete(f"/api/Processes/{draft.id}/")
        self.assertIn(resp.status_code, (200, 204), resp.content)
        draft = Processes.unscoped.get(pk=draft.pk)
        self.assertEqual((draft.archived, draft.is_current_version), (True, False))


# --- 3: the receiving record's count ----------------------------------------------------------

class ReceivingRecordCountTests(_ReviewFixture):

    def test_the_record_prints_the_verdicts_count(self):                               # 3
        from Tracker.reports.adapters.receiving_inspection_record import (
            build_receiving_inspection_record_context)
        lot = self._lot("R-3", status="REJECTED")
        QualityReports.objects.create(tenant=self.tenant, material_lot=lot, status='PENDING',
                                      sample_size=5, accept_number=0, reject_number=1)
        with mock.patch('Tracker.services.qms.receiving_inspection.lot_tally',
                        return_value=(2, 5)):
            ctx = build_receiving_inspection_record_context(lot, self.tenant)
        self.assertEqual(ctx.defectives_found, 2)


# --- 11: a lot's hold notices, per hold --------------------------------------------------------

class HoldNoticeEpisodeTests(_ReviewFixture):

    def test_a_lot_held_again_notifies_again(self):                                    # 11
        from Tracker.services.qms import receiving_inspection as ri
        lot = self._lot("N-1", status="QUARANTINE")
        keys = []
        with mock.patch('Tracker.services.core.notifications.emit',
                        side_effect=lambda *a, **k: keys.append(k['idempotency_key'])):
            for held in (timezone.now() - timedelta(days=2), timezone.now()):
                lot.held_at = held
                ri._emit_supplier_unqualified(lot)
        self.assertEqual(len(set(keys)), 2, keys)


# --- severity floor ---------------------------------------------------------------------------

class CombinedSeverityFloorTests(_AtAStep):

    def test_a_combined_hand_severity_holds_while_the_description_follows(self):
        from Tracker.services.qms.ncr import combine_ncrs, raise_ncr, refresh_description
        part = self._part("P-F", PartsStatus.QUARANTINED)
        first = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                              status='PENDING', description="Burr on face")
        QualityReports.objects.filter(pk=first.pk).update(status='FAIL')  # tenant-safe: fixture
        target = raise_ncr(tenant=self.tenant_a, severity='MINOR', step=self.step, reports=[first])
        other = raise_ncr(tenant=self.tenant_a, description="Cracked housing",
                          severity='CRITICAL', step=self.step, by_hand=True)
        combine_ncrs(target, [other], user=self.user_a)
        # A later record joins the combined NCR.
        joined = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                               status='PENDING', description="Thread galled")
        QualityReports.objects.filter(pk=joined.pk).update(  # tenant-safe: fixture
            status='FAIL', ncr=target)
        target.refresh_from_db()
        refresh_description(target)
        target.refresh_from_db()
        self.assertIn("Thread galled", target.description)
        self.assertEqual(target.severity, 'CRITICAL')
