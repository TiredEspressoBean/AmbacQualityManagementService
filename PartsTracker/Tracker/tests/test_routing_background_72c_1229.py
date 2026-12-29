"""Routing round 3 + background jobs round 3: severity rulings (open CAPAs only; a
withdrawn request asks again); an undone split leaves the sampling family; one supplier's
activation leaves the others; taking a plan out of force ends its tightening; a deleted
training type's whole chain goes; step refs name the in-force process; the tier boundary
in plant days across a DST change; no due date, no reminder; removed members get no
sweep email."""
from datetime import date, datetime, timedelta, timezone as dt_tz
from unittest import mock

from django.contrib.auth import get_user_model

from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class SeverityRulingTests(TenantTestCase):

    def _capa(self, **kw):
        from Tracker.models import CAPA
        return CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MINOR",
                                   problem_statement="x", initiated_by=self.user_a, **kw)

    def test_a_closed_capa_raised_asks_nothing_and_a_withdrawn_request_asks_again(self):
        from Tracker.models import CAPA
        with tenant_context(self.tenant_a.id), \
                mock.patch("Tracker.services.qms.capa.auto_request_capa_approval") as ask:
            closed = self._capa()
            CAPA.objects.filter(pk=closed.pk).update(status="CLOSED")
            closed.refresh_from_db()
            closed.severity = "MAJOR"
            closed.save()
            self.assertEqual(ask.call_count, 0)
            withdrawn = self._capa()
            CAPA.objects.filter(pk=withdrawn.pk).update(approval_required=True, approval_status="NOT_REQUIRED")
            withdrawn.refresh_from_db()
            withdrawn.severity = "CRITICAL"
            withdrawn.save()
            self.assertEqual(ask.call_count, 1)


class _Line(TenantTestCase):
    def setUp(self):
        super().setUp()
        from Tracker.models import Companies, PartTypes, Processes, ProcessStep, Steps
        with tenant_context(self.tenant_a.id):
            self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT72c")
            self.proc = Processes.objects.create(tenant=self.tenant_a, name="Line 72c", part_type=self.pt,
                                                 status="APPROVED")
            self.step = Steps.objects.create(tenant=self.tenant_a, name="Check 72c", part_type=self.pt)
            ProcessStep.objects.create(process=self.proc, step=self.step, order=1)
            self.sup_a = Companies.objects.create(tenant=self.tenant_a, name="Sup A 72c")
            self.sup_b = Companies.objects.create(tenant=self.tenant_a, name="Sup B 72c")


class SamplingTests(_Line):

    def test_an_undone_split_leaves_the_family(self):
        from Tracker.models import Parts, WorkOrder
        from Tracker.services.dwi.sampling_decisions import _planned_cohort_size
        with tenant_context(self.tenant_a.id):
            parent = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-72c", quantity=10, process=self.proc)
            WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-72c-1", quantity=3, process=self.proc,
                                     parent_workorder=parent, archived=True)   # the undone split
            part = Parts.objects.create(tenant=self.tenant_a, ERP_id="P-72c", work_order=parent,
                                        part_type=self.pt, step=self.step)
            self.assertEqual(_planned_cohort_size(part), 10)

    def _plan(self, name, supplier=None, active=True, fallback=None):
        from Tracker.models import SamplingRuleSet
        return SamplingRuleSet.create_with_rules(
            part_type=self.pt, process=self.proc, step=self.step, name=name, supplier=supplier,
            active=active, fallback_ruleset=fallback, rules=[{"rule_type": "EVERY_NTH_PART", "value": 5}])

    def test_one_suppliers_activation_leaves_the_others(self):
        from Tracker.services.mes.sampling_ruleset import activate_sampling_ruleset
        with tenant_context(self.tenant_a.id):
            b = self._plan("B 72c", supplier=self.sup_b)
            a_new = self._plan("A new 72c", supplier=self.sup_a, active=False)
            activate_sampling_ruleset(a_new)
            b.refresh_from_db()
            self.assertTrue(b.active)

    def test_switching_a_plan_off_ends_its_tightening(self):
        from Tracker.models import SamplingRuleSet, SamplingTriggerState, WorkOrder
        from Tracker.services.mes.sampling_ruleset import deactivate_sampling_ruleset
        with tenant_context(self.tenant_a.id):
            fb = SamplingRuleSet.create_with_rules(part_type=self.pt, process=self.proc, step=self.step,
                                                   name="FB 72c", is_fallback=True,
                                                   rules=[{"rule_type": "PERCENTAGE", "value": 100}])
            primary = self._plan("P 72c", fallback=fb)
            wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-72c-T", quantity=1, process=self.proc)
            trig = SamplingTriggerState.objects.create(tenant=self.tenant_a, ruleset=fb, work_order=wo,
                                                       step=self.step, active=True)
            deactivate_sampling_ruleset(primary)
            trig.refresh_from_db()
            fb.refresh_from_db()
            self.assertEqual((trig.active, fb.active), (False, False))

    def test_a_step_is_named_by_its_in_force_process(self):
        from Tracker.models import Processes, ProcessStep
        from Tracker.services.step_refs import step_refs
        with tenant_context(self.tenant_a.id):
            draft = Processes.objects.create(tenant=self.tenant_a, name="AAA draft 72c", part_type=self.pt)
            ProcessStep.objects.create(process=draft, step=self.step, order=1)
            self.assertEqual(step_refs([self.step.id])[self.step.id], "Line 72c > Check 72c")


class TrainingChainTests(TenantTestCase):

    def test_deleting_a_type_archives_every_version(self):
        from Tracker.models import TrainingType
        from Tracker.services.training import archive_training_type
        with tenant_context(self.tenant_a.id):
            v1 = TrainingType.objects.create(tenant=self.tenant_a, name="Chain 72c")
            v2 = TrainingType.objects.create(tenant=self.tenant_a, name="Chain 72c", previous_version=v1)
            TrainingType.objects.filter(pk=v1.pk).update(is_current_version=False)
            archive_training_type(TrainingType.objects.get(pk=v2.pk))
            self.assertFalse(TrainingType.objects.filter(pk__in=[v1.pk, v2.pk], archived=False).exists())


class ReminderTests(TenantTestCase):

    def _task(self, deadline, sent):
        from Tracker.models import NotificationTask
        from Tracker.tasks import CAPA_REMINDER_TIERS
        return NotificationTask(tenant=self.tenant_a, recipient=self.user_a, notification_type="CAPA_REMINDER",
                                channel_type="EMAIL", interval_type="DEADLINE_BASED", deadline=deadline,
                                escalation_tiers=CAPA_REMINDER_TIERS, last_sent_at=sent,
                                next_send_at=sent, created_at=sent)

    def test_the_tier_boundary_is_a_plant_midnight_across_spring_forward(self):
        from Tracker.services.core.clock import plant_midnight
        from Tracker.services.core.notification import calculate_next_send
        self.tenant_a.default_timezone = "America/New_York"
        self.tenant_a.save(update_fields=["default_timezone"])
        deadline = plant_midnight(date(2027, 4, 1), self.tenant_a)
        sent = plant_midnight(date(2027, 2, 20), self.tenant_a) + timedelta(hours=8)    # 40 days out
        self.assertEqual(calculate_next_send(self._task(deadline, sent)),
                         plant_midnight(date(2027, 3, 4), self.tenant_a))               # 28 days out
        # June control (no clock change in the span)
        deadline = plant_midnight(date(2027, 7, 30), self.tenant_a)
        sent = plant_midnight(date(2027, 6, 20), self.tenant_a) + timedelta(hours=8)
        self.assertEqual(calculate_next_send(self._task(deadline, sent)),
                         plant_midnight(date(2027, 7, 2), self.tenant_a))

    def test_no_due_date_no_reminder(self):
        from Tracker.models import CAPA, NotificationTask
        from Tracker.notifications.handlers import validate_capa_send
        from django.contrib.contenttypes.models import ContentType
        with tenant_context(self.tenant_a.id):
            capa = CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MINOR",
                                       problem_statement="x", status="OPEN", assigned_to=self.user_a)
            task = NotificationTask.objects.create(
                tenant=self.tenant_a, recipient=self.user_a, notification_type="CAPA_REMINDER",
                channel_type="EMAIL", interval_type="DEADLINE_BASED", status="PENDING",
                next_send_at=datetime.now(dt_tz.utc), related_content_type=ContentType.objects.get_for_model(CAPA),
                related_object_id=str(capa.id))
            self.assertFalse(validate_capa_send(task))
            self.assertEqual(task.status, "CANCELLED")

    def test_a_removed_member_gets_no_sweep_email(self):
        from django.test import override_settings
        from Tracker.models import TenantMembership
        from Tracker.tasks import _sweep_send
        gone = get_user_model().objects.create_user(username="g72c@x.test", email="g72c@x.test", tenant=self.tenant_a)
        TenantMembership.objects.update_or_create(user=gone, tenant=self.tenant_a,
                                                  defaults={"status": TenantMembership.Status.SUSPENDED})
        with override_settings(EMAIL_ENABLED=True), mock.patch("django.core.mail.send_mail") as send:
            self.assertFalse(_sweep_send("s", "m", gone, self.tenant_a))
        send.assert_not_called()
