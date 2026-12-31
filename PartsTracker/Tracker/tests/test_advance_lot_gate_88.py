"""N14: /advance_lot is a lead's deliberate push of a named lot — gated like a force
advance (force_advance_part), with a reason recorded on each move. Then it acts for the
lot: it moves units past a step whose work wasn't recorded (the N9 waiver), on record."""
from Tracker.models import PartTypes, StepTransitionLog
from Tracker.presets import get_preset
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_advancement_engine import _build_lot


class AdvanceLotGateTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model
        User = get_user_model()
        t = self.tenant_a
        self.op = User.objects.create_user(username="al-op", email="al-op@t.test", password="Al-pass-12345", tenant=t)
        self.lead = User.objects.create_user(username="al-lead", email="al-lead@t.test", password="Al-pass-12345",
                                             tenant=t)
        self.grant_tenant_permissions(self.op, t, get_preset('operator')['permissions'])
        self.grant_tenant_permissions(self.lead, t, get_preset('shift_lead')['permissions'])
        pt = PartTypes.objects.create(tenant=t, name="AdvLot", ID_prefix="AL")
        # Two units at a step whose only instruction is optional, nobody started there.
        self.lot = _build_lot(tenant=t, user=self.lead, part_type=pt, num_steps=2, num_parts=2,
                              substeps_override={0: 1, 1: 0}, wo_erp_id="WO-AL1")
        for s in self.lot['substeps_by_step'][0]:
            s.is_optional = True
            s.save(update_fields=['is_optional'])
        from Tracker.models import StepExecution
        StepExecution.objects.filter(pk__in=[e.pk for e in self.lot['execs']]).update(status='PENDING',
                                                                                      started_at=None)

    def _post(self, user, **body):
        self.authenticate_as(user, self.tenant_a)
        return self.client.post("/api/Parts/advance_lot/", {"work_order_id": str(self.lot['wo'].id),
                                                            "step_id": str(self.lot['steps'][0].id), **body},
                                format='json')

    def _at_first_step(self):
        return [p.step_id == self.lot['steps'][0].id for p in self._parts()]

    def _parts(self):
        for p in self.lot['parts']:
            p.refresh_from_db()
        return self.lot['parts']

    def test_an_operator_cannot_push_a_lot(self):
        r = self._post(self.op, reason="trying")
        self.assertEqual(r.status_code, 403, r.content[:300])
        self.assertTrue(all(self._at_first_step()))

    def test_a_lead_must_give_a_reason(self):
        r = self._post(self.lead)
        self.assertEqual(r.status_code, 400, r.content[:300])
        self.assertTrue(all(self._at_first_step()))

    def test_a_lead_with_a_reason_moves_the_lot_on_record(self):
        r = self._post(self.lead, reason="Paper traveler signed; entered late")
        self.assertEqual(r.status_code, 200, r.content[:300])
        self.assertFalse(any(self._at_first_step()), r.json())
        for p in self._parts():
            # The move off the pushed step (a cascade onward is the engine's, not the push).
            log = StepTransitionLog.objects.filter(part=p, step=self.lot['steps'][1]).first()
            self.assertIsNotNone(log)
            self.assertEqual(log.reason, "Paper traveler signed; entered late")
            self.assertEqual(log.authorized_by_id, self.lead.id)
