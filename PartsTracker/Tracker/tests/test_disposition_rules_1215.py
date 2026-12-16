"""Batch 41 — disposition decisions and routing simplified (user rulings 2026-12-15), and
the quality hunt part 1 round 4 fixes. Each test failed on the code before the change.

A/B: one rule for a part's state across its dispositions (part_decisions), one routing
path. An old closed MRB escalation never governs; use as is never carries a part past an
undone rework. C: the first scrap ends the part and closes its other decisions as moot.
D: a carried-out part decision isn't re-decided; a QA manager corrects it, reopening what
it closed. E1–E5: the round 4 hunt.
"""
from django.core.exceptions import ValidationError
from django.utils import timezone

from Tracker.models import PartsStatus, QualityReports, QuarantineDisposition, StepExecution
from Tracker.tests.base import make_disposition
from Tracker.tests.test_core_release_scrap_1215 import _Fixture as _CoreFixture
from Tracker.tests.test_customer_return import _ReturnFixture
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep
from Tracker.tests.test_visit_cap import RepeatFailureReachesMrbTests


# --- A/B through the real MRB routing --------------------------------------------------------

class RoutingRulesTests(RepeatFailureReachesMrbTests):

    def _hold(self, step):
        from Tracker.models import Parts
        Parts.objects.filter(pk=self.part.pk).update(step=step, part_status=PartsStatus.QUARANTINED)
        self.part.refresh_from_db()

    def test_a_part_with_mrb_history_routes_a_later_rework(self):
        from Tracker.services.qms.disposition import decide_disposition, route_after_decision
        # Long ago: an escalation, decided and closed.
        make_disposition(tenant=self.tenant, part=self.part, step=self.mrb,
                         escalated_from_step=self.inspect, disposition_type="USE_AS_IS",
                         current_state="CLOSED", decision_authorized_by=self.user)
        self._hold(self.inspect)
        d = make_disposition(tenant=self.tenant, part=self.part, step=self.inspect)
        decide_disposition(d, disposition_type="REWORK", authorized_by=self.user)
        route_after_decision(d, self.user)
        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.rework)

    def test_mrb_use_as_is_with_a_pending_rework_twin_goes_to_rework(self):
        from Tracker.services.qms.disposition import decide_disposition, route_after_decision
        self._hold(self.mrb)
        escalation = make_disposition(tenant=self.tenant, part=self.part, step=self.mrb,
                                      escalated_from_step=self.inspect)
        twin = make_disposition(tenant=self.tenant, part=self.part, step=self.mrb, ncr=escalation.ncr)
        decide_disposition(twin, disposition_type="REWORK", authorized_by=self.user)
        route_after_decision(twin, self.user)
        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.mrb)             # held for the escalation
        decide_disposition(escalation, disposition_type="USE_AS_IS", authorized_by=self.user,
                           customer_approval={"reference": "CONC-41"})
        route_after_decision(escalation, self.user)
        self.part.refresh_from_db()
        self.assertEqual(self.part.step, self.rework)          # the undone rework governs


# --- C and D: scrap once; corrections --------------------------------------------------------

class ScrapOnceAndCorrectionTests(_AtAStep):

    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['approve_disposition'])
        self.part = self._part("P-41", PartsStatus.QUARANTINED)
        StepExecution.objects.create(tenant=self.tenant_a, part=self.part, step=self.step,
                                     visit_number=1, status="IN_PROGRESS")

    def test_the_first_scrap_closes_the_other_as_moot_and_a_correction_reopens_it(self):
        from Tracker.services.qms.disposition import decide_disposition
        first = make_disposition(tenant=self.tenant_a, part=self.part, step=self.step)
        other = make_disposition(tenant=self.tenant_a, part=self.part, step=self.step, ncr=first.ncr)
        decide_disposition(first, disposition_type="SCRAP", authorized_by=self.user_a)
        self.part.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.part.part_status, PartsStatus.SCRAPPED)
        self.assertEqual((other.current_state, other.disposition_type, other.moot_under_id),
                         ("CLOSED", "", first.pk))
        from Tracker.services.qms.disposition import correct_decision
        first.refresh_from_db()
        correct_decision(first, disposition_type="REWORK", user=self.user_a,
                         reason="Scrapped the wrong unit")
        other.refresh_from_db()
        self.part.refresh_from_db()
        self.assertEqual(other.current_state, "OPEN")
        self.assertEqual(self.part.part_status, PartsStatus.QUARANTINED)   # held for the reopened one
        first.refresh_from_db()
        self.assertIn("Corrected from Scrap to Rework", first.resolution_notes)

    def test_a_carried_out_scrap_isnt_re_decided_in_place(self):
        from Tracker.services.qms.disposition import decide_disposition
        d = make_disposition(tenant=self.tenant_a, part=self.part, step=self.step)
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user_a)
        d.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "has been carried out"):
            decide_disposition(d, disposition_type="REWORK", authorized_by=self.user_a,
                               notes="wrong unit")

    def test_a_unit_at_the_customer_refuses_every_re_decision(self):                     # E5
        from Tracker.models import Parts
        from Tracker.services.qms.disposition import decide_disposition
        d = make_disposition(tenant=self.tenant_a, part=self.part, step=self.step,
                             disposition_type="REWORK", decision_authorized_by=self.user_a)
        Parts.objects.filter(pk=self.part.pk).update(part_status=PartsStatus.SHIPPED)
        d.refresh_from_db()
        with self.assertRaises(ValueError):
            decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                               customer_approval={"reference": "C-1"})


# --- E1: a combined load NCR keeps its load --------------------------------------------------

class CombinedLoadNcrTests(_AtAStep):

    def test_a_second_failure_on_a_combined_load_joins_the_combined_ncr(self):
        from Tracker.models import BatchExecution
        from Tracker.services.qms.ncr import combine_ncrs, ncr_for_failed_report, raise_ncr
        batch = BatchExecution.objects.create(tenant=self.tenant_a, work_order=self.wo,
                                              step=self.step, started_by=self.user_a)

        def failed():
            r = QualityReports.objects.create(tenant=self.tenant_a, batch_execution=batch,
                                              step=self.step, status="PENDING")
            QualityReports.objects.filter(pk=r.pk).update(status="FAIL")  # tenant-safe: fixture
            r.refresh_from_db()
            return r
        load_ncr, created = ncr_for_failed_report(failed())
        self.assertTrue(created)
        target = raise_ncr(tenant=self.tenant_a, description="Same cause", step=self.step, by_hand=True)
        combine_ncrs(target, [load_ncr], user=self.user_a)
        ncr, created = ncr_for_failed_report(failed())
        self.assertEqual((ncr.pk, created), (target.pk, False))


# --- E2: a corrected scrap reopens the customer return ----------------------------------------

class CorrectedReturnTests(_ReturnFixture):

    def test_correcting_scrap_to_return_to_customer_reopens_the_return(self):
        from Tracker.services.qms.disposition import correct_decision
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['approve_disposition'])
        cr = self._receive()
        d = self._decide(cr, "SCRAP")
        cr.refresh_from_db()
        self.assertNotEqual(cr.status, "OPEN")
        correct_decision(d, disposition_type="RETURN_TO_CUSTOMER", user=self.user_a,
                         reason="Customer wants it back as is")
        cr.refresh_from_db()
        self.assertEqual(cr.status, "OPEN")


# --- E3: removing a fitted component names who decided ---------------------------------------

class FittedComponentRemovalTests(_CoreFixture):

    def test_scrapping_a_fitted_component_reopens_the_rebuilt_units_order_with_a_user(self):
        from Tracker.models import Core, Parts, RecordEdit, WorkOrder
        from Tracker.services.mes.assembly_usage import install_assembly_usage
        from Tracker.services.qms.disposition import decide_disposition
        core = self._core('CORE-EX-41', 'EXCHANGE', step='Clean')
        comp = Parts.objects.create(tenant=self.tenant_a, ERP_id="NZ-41", part_type=self.nozzle,
                                    part_status=PartsStatus.IN_STOCK)
        install_assembly_usage(tenant=self.tenant_a, assembly=core.part, component=comp, user=self.user_a)
        Core.objects.filter(pk=core.pk).update(status='REBUILT')
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status='COMPLETED',
                                                       auto_closed_by=core.part)
        comp.refresh_from_db()
        d = make_disposition(tenant=self.tenant_a, part=comp, description="Cracked")
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user_a)
        comp.refresh_from_db()
        self.assertEqual(comp.part_status, PartsStatus.SCRAPPED)
        self.assertEqual(WorkOrder.objects.get(pk=self.wo.pk).workorder_status, 'IN_PROGRESS')
        self.assertTrue(RecordEdit.objects.filter(object_id=self.wo.pk, edited_by=self.user_a).exists())


# --- E4: no verified RCA without a root cause ------------------------------------------------

class BlankRootCauseTests(_AtAStep):

    def test_an_rca_with_a_blank_root_cause_isnt_verified(self):
        from Tracker.models import CAPA, RcaRecord
        from Tracker.services.qms.rca import verify_root_cause
        capa = CAPA.objects.create(tenant=self.tenant_a, capa_type='CORRECTIVE', severity='MAJOR',
                                   problem_statement="Leaks", initiated_by=self.user_a,
                                   assigned_to=self.user_a)
        rca = RcaRecord.objects.create(tenant=self.tenant_a, capa=capa, rca_method='five_whys',
                                       problem_description='Leaks', root_cause_summary='  ',
                                       conducted_by=self.user_a, conducted_date=timezone.now().date())
        from django.contrib.auth import get_user_model
        reviewer = get_user_model().objects.create_user(username="rev41", email="r41@x.test",
                                                        password="x", tenant=self.tenant_a)
        with self.assertRaises(ValidationError):
            verify_root_cause(rca, reviewer)
