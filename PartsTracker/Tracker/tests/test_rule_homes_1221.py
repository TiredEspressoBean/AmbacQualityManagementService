"""Who may act here, what a write may change, and the one production machine on a visit."""
import datetime as dt
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import (
    Parts, PartsStatus, PartTypes, StepExecution, Steps, TenantMembership,
)
from Tracker.tests.base import TenantTestCase
from Tracker.tests.io_base import ImportExportTestCase
from Tracker.tests.test_outside_process import _OSPFixtureMixin

NY = ZoneInfo("America/New_York")


def _fresh_user(tenant, name, **extra):
    return get_user_model().objects.create_user(
        username=name, email=f"{name}@rules.test", password="x", tenant=tenant, **extra)


def _visit(tenant, name, **extra):
    pt = PartTypes.objects.create(tenant=tenant, name=f"PT {name}")
    step = Steps.objects.create(tenant=tenant, part_type=pt, name=f"Step {name}")
    part = Parts.objects.create(tenant=tenant, ERP_id=f"P-{name}", part_type=pt, step=step,
                                part_status=PartsStatus.IN_PROGRESS)
    return StepExecution.objects.create(tenant=tenant, part=part, step=step, **extra)


# --- Who can be handed a step: working staff, by membership, not suspended here ----------

class FloorWorkMemberTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.ex = _visit(self.tenant_a, "fw", status="IN_PROGRESS", assigned_to=self.user_a,
                         started_at=timezone.now())

    def _candidate_ids(self):
        from Tracker.services.mes.in_flight import hand_off_candidates
        return {c.user_id for c in hand_off_candidates(self.ex)}

    def test_a_suspended_member_is_neither_candidate_nor_target(self):
        from django.core.exceptions import ValidationError
        from Tracker.services.mes.in_flight import takes_floor_work
        from Tracker.services.mes.lifecycle import reassign_execution
        gone = _fresh_user(self.tenant_a, "goneop")
        self.grant_tenant_permissions(gone, self.tenant_a, ["add_substepcompletion"])
        self.assertIn(gone.id, self._candidate_ids())
        TenantMembership.objects.update_or_create(
            user=gone, tenant=self.tenant_a,
            defaults={"status": TenantMembership.Status.SUSPENDED})
        gone.clear_permission_cache(self.tenant_a)
        self.assertFalse(takes_floor_work(gone, self.tenant_a))
        self.assertNotIn(gone.id, self._candidate_ids())
        with self.assertRaises(ValidationError):
            reassign_execution(self.ex, by=self.user_a, to=gone, reason="cover the shift")

    def test_a_member_from_another_home_tenant_is_staff_here(self):
        from Tracker.services.core.tenant_membership import active_staff
        visitor = _fresh_user(self.tenant_b, "visitorop")
        TenantMembership.objects.update_or_create(
            user=visitor, tenant=self.tenant_a,
            defaults={"status": TenantMembership.Status.ACTIVE})
        self.assertTrue(active_staff(self.tenant_a).filter(pk=visitor.pk).exists())


# --- Self-certified: the import certifies; a note isn't a certification ------------------

class TrainingImportSelfCertifiedTests(ImportExportTestCase):
    endpoint = "TrainingRecords"
    tenant_slug = "selfcert-import"

    @classmethod
    def build_fixtures(cls):
        from Tracker.models import TrainingType
        TrainingType.objects.create(tenant=cls.tenant, name="Torque")

    def test_the_loaders_own_row_is_marked(self):
        from Tracker.models import TrainingRecord
        body = self.import_csv(
            "user,training_type,completed_date,level\n"
            f"{self.user.email},Torque,2026-12-01,3\n", mode="create")
        self.assertEqual(body["summary"]["created"], 1, body)
        self.assertTrue(TrainingRecord.objects.get(user=self.user).self_certified)


class TrainingNoteEditTests(TenantTestCase):

    def test_the_trainee_editing_a_note_doesnt_mark_it(self):
        from Tracker.models import TrainingType
        from Tracker.services.training import create_training_record, update_training_record
        tt = TrainingType.objects.create(tenant=self.tenant_a, name="Lapping")
        trainer = _fresh_user(self.tenant_a, "trainer1")
        record = create_training_record(
            certified_by=trainer, tenant=self.tenant_a, user=self.user_a, training_type=tt,
            trainer=trainer, completed_date=dt.date(2026, 12, 1))
        self.assertFalse(record.self_certified)
        update_training_record(record, certified_by=self.user_a, notes="Typo fixed")
        record.refresh_from_db()
        self.assertFalse(record.self_certified)
        update_training_record(record, certified_by=self.user_a, completed_date=dt.date(2026, 12, 2))
        record.refresh_from_db()
        self.assertTrue(record.self_certified)


# --- A step's sampling plan: only the live primary is shown --------------------------------

class ResolvedSamplingRulesTests(TenantTestCase):

    def test_a_deleted_suppliers_plan_isnt_shown(self):
        from Tracker.models import Companies, SamplingRuleSet
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Nut")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Receive nut",
                                    step_type="RECEIVING")
        vendor = Companies.objects.create(tenant=self.tenant_a, name="Nut Co")
        SamplingRuleSet.objects.create(tenant=self.tenant_a, part_type=pt, step=step,
                                       name="Any supplier", active=True)
        SamplingRuleSet.objects.create(tenant=self.tenant_a, part_type=pt, step=step,
                                       supplier=vendor, name="Deleted", active=True,
                                       archived=True)
        resolved = step.get_resolved_sampling_rules(supplier=vendor)
        self.assertIsNone(resolved["active_ruleset"]["id"])


# --- A core's number carries the plant's year ---------------------------------------------

class CoreNumberYearTests(TenantTestCase):

    def test_new_years_eve_evening_in_new_york_is_still_that_year(self):
        from Tracker.models import Core
        self.tenant_a.default_timezone = "America/New_York"
        self.tenant_a.save(update_fields=["default_timezone"])
        evening = dt.datetime(2026, 12, 31, 20, 0, tzinfo=NY)   # 01:00 UTC, 2027-01-01
        with mock.patch("django.utils.timezone.now", return_value=evening):
            number = Core.generate_core_number(self.tenant_a)
        self.assertTrue(number.startswith("CORE-2026-"), number)


# --- What a write may change ---------------------------------------------------------------

class ReadOnlyFieldTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.authenticate_superuser(tenant=self.tenant_a)

    def test_a_boms_status_moves_only_by_its_actions(self):
        from Tracker.models import BOM
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pump")
        bom = BOM.objects.create(tenant=self.tenant_a, part_type=pt, revision="A", status="DRAFT")
        r = self.client.patch(f"/api/BOMs/{bom.id}/", {"status": "RELEASED"}, format="json")
        self.assertIn(r.status_code, (200, 400), r.content)
        bom.refresh_from_db()
        self.assertEqual(bom.status, "DRAFT")

    def test_a_visits_status_and_routing_fields_arent_patched(self):
        ex = _visit(self.tenant_a, "se", status="IN_PROGRESS", started_at=timezone.now())
        other = Steps.objects.create(tenant=self.tenant_a, part_type=ex.step.part_type, name="Else")
        r = self.client.patch(f"/api/StepExecutions/{ex.id}/", {"status": "COMPLETED"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.client.patch(f"/api/StepExecutions/{ex.id}/",
                          {"next_step": str(other.id), "decision_result": "PASS"}, format="json")
        ex.refresh_from_db()
        self.assertEqual((ex.status, ex.next_step_id, ex.decision_result), ("IN_PROGRESS", None, ""))

    def test_the_wip_summary_answers(self):
        from Tracker.models import Processes, ProcessStep
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Wip")
        process = Processes.objects.create(tenant=self.tenant_a, name="Wip route", part_type=pt)
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Wip step")
        ProcessStep.objects.create(process=process, step=step, order=1)
        r = self.client.get("/api/StepExecutions/wip_summary/", {"process": str(process.id)})
        self.assertEqual(r.status_code, 200, r.content)


class TimeEntryNotesTests(TenantTestCase):

    def test_anothers_entry_isnt_yours_to_edit(self):
        from Tracker.models import TimeEntry
        other = _fresh_user(self.tenant_a, "noteowner")
        entry = TimeEntry.objects.create(tenant=self.tenant_a, user=other, entry_type="PRODUCTION",
                                         start_time=timezone.now() - dt.timedelta(hours=1))
        me = _fresh_user(self.tenant_a, "noteeditor")
        self.grant_tenant_permissions(me, self.tenant_a, ["view_timeentry", "change_timeentry",
                                                          "full_tenant_access"])
        self.authenticate_as(me, self.tenant_a)
        r = self.client.patch(f"/api/TimeEntries/{entry.id}/", {"notes": "not mine"}, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        self.grant_tenant_permissions(other, self.tenant_a, ["view_timeentry", "change_timeentry",
                                                             "full_tenant_access"])
        self.authenticate_as(other, self.tenant_a)
        r = self.client.patch(f"/api/TimeEntries/{entry.id}/", {"notes": "mine"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)


# --- Outside process: a shipment with parts away stays; a decided return ends its request -

class OspShipmentTests(_OSPFixtureMixin, TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.services.mes import outside_process as osp
        self._build_fixtures(n_parts=2)
        self.shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        self.authenticate_superuser(tenant=self.tenant_a)

    def test_it_isnt_deleted_or_archived_while_parts_are_away(self):
        r = self.client.patch(f"/api/OutsideProcessShipments/{self.shipment.id}/",
                              {"archived": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.shipment.refresh_from_db()
        self.assertFalse(self.shipment.archived)
        r = self.client.delete(f"/api/OutsideProcessShipments/{self.shipment.id}/")
        self.assertEqual(r.status_code, 400, r.content)
        self.shipment.refresh_from_db()
        self.assertFalse(self.shipment.archived)

    def _unfinished_return(self):
        from Tracker.models import QualityReports
        from Tracker.services.mes import outside_process as osp
        report = osp.receive_parts_back(self.shipment, self.user_a)
        QualityReports.objects.filter(pk=report.pk).update(
            sample_size=5, accept_number=0, reject_number=1)
        report.refresh_from_db()
        return report

    def test_rejecting_cancels_the_request_to_accept_it_unfinished(self):
        from Tracker.services.mes import outside_process as osp
        from Tracker.services.qms.receiving_inspection import (
            ACCEPT_REQUESTED, pending_accept_incomplete, request_accept_incomplete)
        report = self._unfinished_return()
        asker = _fresh_user(self.tenant_a, "ospasker")
        outcome, _ = request_accept_incomplete(report, asker, "Vendor cert covers the lot")
        self.assertEqual(outcome, ACCEPT_REQUESTED)
        osp.reject_return(report, self.user_a)
        self.assertIsNone(pending_accept_incomplete(report))

    def test_an_approved_unfinished_accept_leaves_refused_parts_workable(self):
        from Tracker.services.mes import outside_process as osp
        report = self._unfinished_return()
        with mock.patch("Tracker.services.mes.parts.advance_part_step",
                        side_effect=ValueError("gate refused")):
            osp.accept_return(report, self.user_a, incomplete_approved=True)
        for part in self.parts:
            part.refresh_from_db()
            self.assertEqual((part.part_status, part.step_id),
                             (PartsStatus.IN_PROGRESS, self.osp_step.id))
            self.assertTrue(StepExecution.objects.open()
                            .filter(part=part, step=self.osp_step).exists())


# --- One production machine per visit ------------------------------------------------------

class ProductionLinkTests(TenantTestCase):

    def test_start_work_on_another_machine_replaces_it_and_tools_stay(self):
        from Tracker.models import Equipments
        from Tracker.models.qms import StepExecutionEquipment
        from Tracker.services.life_tracking.tool_life import stamp
        from Tracker.services.mes.equipment import production_link
        from Tracker.services.mes.gates import record_machine
        ex = _visit(self.tenant_a, "pl", status="PENDING")
        planned = Equipments.objects.create(tenant=self.tenant_a, name="CNC-planned")
        used = Equipments.objects.create(tenant=self.tenant_a, name="CNC-used")
        tool = Equipments.objects.create(tenant=self.tenant_a, name="Fixture-1")
        StepExecutionEquipment.objects.create(step_execution=ex, equipment=planned, role="PRODUCTION")
        stamp(ex, tool)
        record_machine(ex, used)
        self.assertEqual(production_link(ex).equipment_id, used.id)
        self.assertEqual(StepExecutionEquipment.objects.filter(
            step_execution=ex, role="PRODUCTION").count(), 1)
        self.assertTrue(StepExecutionEquipment.objects.filter(
            step_execution=ex, equipment=tool, role="TOOL").exists())
