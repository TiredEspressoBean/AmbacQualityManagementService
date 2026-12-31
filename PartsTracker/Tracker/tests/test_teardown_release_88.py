"""Teardown under manual release (ruling 12/30, option (b)): only someone with release
rights releases. A shift lead's teardown is released and under way; an operator's is
created unreleased, disassembly not started, and the floor refuses it until the planner
releases it."""
from datetime import date

from django.contrib.auth import get_user_model

from Tracker.models import OptimizationConfig
from Tracker.models.scheduling import ReleaseMode
from Tracker.presets import get_preset
from Tracker.services.reman.core_part import create_core
from Tracker.tests import test_bulk_actions as ba
from Tracker.tests.base import TenantTestCase


class TeardownReleaseTests(ba.BulkActionsBaseTestCase):

    def setUp(self):
        super().setUp()
        User = get_user_model()
        OptimizationConfig.objects.update_or_create(tenant=self.tenant,
                                                    defaults={'release_mode': ReleaseMode.MANUAL})
        self.op = User.objects.create_user(username="td-op", email="td-op@t.test", password="Td-pass-12345",
                                           tenant=self.tenant)
        self.lead = User.objects.create_user(username="td-lead", email="td-lead@t.test",
                                             password="Td-pass-12345", tenant=self.tenant)
        TenantTestCase.grant_tenant_permissions(self, self.op, self.tenant, get_preset('operator')['permissions'])
        TenantTestCase.grant_tenant_permissions(self, self.lead, self.tenant,
                                                get_preset('shift_lead')['permissions'])

    def _core(self, number):
        return create_core(tenant=self.tenant, core_number=number, core_type=self.injector_type,
                           received_date=date.today(), received_by=self.user, condition_grade='A')

    def test_an_operators_teardown_waits_for_the_planner(self):
        from Tracker.services.mes.gates import GateCode, StartRefused
        from Tracker.services.mes.lifecycle import start_execution
        from Tracker.services.mes.parts import open_visit
        from Tracker.services.reman.teardown import start_teardown_batch
        core = self._core("TDR-1")
        wo = start_teardown_batch([core], self.op)
        wo.refresh_from_db()
        core.refresh_from_db()
        self.assertIsNone(wo.released_at, "an operator released a job")
        self.assertEqual(core.status, 'RECEIVED', "disassembly started on an unreleased job")
        part = core.part
        part.refresh_from_db()
        visit = open_visit(tenant=self.tenant, part=part, step=part.step)
        with self.assertRaises(StartRefused) as caught:
            start_execution(visit, self.op)
        self.assertTrue(any(b.code == GateCode.WORK_ORDER_NOT_WORKABLE and "released" in b.message
                            for b in caught.exception.blockers), [b.message for b in caught.exception.blockers])

    def test_the_operator_is_told_it_waits_for_the_planner(self):
        from rest_framework.test import APIClient
        core = self._core("TDR-3")
        client = APIClient()
        client.force_authenticate(user=self.op)
        client.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))
        r = client.post("/api/Cores/start_teardown_batch/", {"core_ids": [str(core.id)]}, format="json")
        self.assertEqual(r.status_code, 201, r.content[:300])
        self.assertFalse(r.json()['started'], r.json())
        self.assertIn("waiting for the planner", r.json()['detail'])

    def test_a_shift_leads_teardown_is_released_and_under_way(self):
        from Tracker.services.reman.teardown import start_teardown_batch
        core = self._core("TDR-2")
        wo = start_teardown_batch([core], self.lead)
        wo.refresh_from_db()
        core.refresh_from_db()
        self.assertIsNotNone(wo.released_at)
        self.assertEqual(wo.released_by_id, self.lead.id)
        self.assertEqual(core.status, 'IN_DISASSEMBLY')
