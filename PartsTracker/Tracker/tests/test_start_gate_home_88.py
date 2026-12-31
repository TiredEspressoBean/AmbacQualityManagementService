"""N8, N11, N13: what the work queue offers is what Start Work accepts, by one rule.

- N8: under manual release, a unit of a job not released is refused at Start Work (no
  override); under auto release nothing changes.
- N11: the queue applies the training gate per operator: an untrained operator is
  offered nothing at a training-gated step, and told why.
- N13: an eligible-only machine step with no machine that can run is blocked in the
  queue, and Start Work with no machine chosen is refused there too.
"""
from datetime import timedelta

from Tracker.models import CalibrationRecord, Parts
from Tracker.tests import test_shop_floor_scenario_1230 as scenario

_at = scenario._at


class StartGateHomeTests(scenario.ShopFloorScenarioTests):
    test_the_floor_holds_through_a_job = None   # the scenario runs in its own module

    def setUp(self):
        super().setUp()
        from Tracker.services.mes.order_line import plan_order_line
        with self._now(_at(5, 6)):
            self.wo = plan_order_line(self.line, user=self.lead)
        self.unit = Parts.objects.filter(work_order=self.wo).order_by('ERP_id').first()

    def _release(self):
        from Tracker.services.mes.release import release_work_order
        with self._now(_at(5, 6, 1)):
            release_work_order(self.wo, self.lead, override_reason="test")

    def _row(self, user, at):
        self.authenticate_as(user, self.tenant_a)
        with self._now(at):
            r = self.client.get("/api/WorkQueue/", {"wo": str(self.wo.id)})
        self.assertEqual(r.status_code, 200, r.content[:300])
        body = r.json()
        rows = body.get('results', []) if isinstance(body, dict) else body
        return next((row for row in rows if row['step'] == str(self.machine_step.id)), None)

    # --- N8 ---------------------------------------------------------------------------

    def test_an_unreleased_job_is_refused_at_start_under_manual_release(self):
        from Tracker.services.mes.gates import GateCode, StartRefused
        err = self._probe(self.unit, self.ann, _at(5, 6, 5))
        self.assertIsInstance(err, StartRefused, f"started a unit of an unreleased job: {err!r}")
        self.assertTrue(any(b.code == GateCode.WORK_ORDER_NOT_WORKABLE and "released" in b.message
                            for b in err.blockers), [b.message for b in err.blockers])

    def test_an_unreleased_job_starts_under_auto_release(self):
        from Tracker.models import OptimizationConfig
        from Tracker.models.scheduling import ReleaseMode
        OptimizationConfig.objects.filter(tenant=self.tenant_a).update(release_mode=ReleaseMode.AUTO)
        self.assertIsNone(self._probe(self.unit, self.ann, _at(5, 6, 5)))

    # --- N11 --------------------------------------------------------------------------

    def test_the_queue_offers_an_untrained_operator_nothing_at_a_training_gated_step(self):
        self._release()
        mine = self._row(self.ann, _at(5, 6, 5))
        self.assertTrue(mine and mine['qty_startable'] > 0, f"the trained operator is offered nothing: {mine}")
        theirs = self._row(self.newbie, _at(5, 6, 5))
        offered = 0 if theirs is None or theirs['readiness'] == 'blocked' else theirs['qty_startable']
        self.assertEqual(offered, 0, f"the untrained operator is offered {offered}: {theirs}")
        if theirs is not None:
            self.assertIn("train", (theirs['blocked_reason'] or '').lower(), theirs)

    # --- N13 --------------------------------------------------------------------------

    def _lapse(self):
        CalibrationRecord.objects.filter(equipment=self.cnc).update(due_date=_at(4, 8).date() - timedelta(days=1))

    def test_the_queue_blocks_an_eligible_only_step_whose_machines_cannot_run(self):
        self._release()
        self._lapse()
        row = self._row(self.ann, _at(5, 6, 5))
        self.assertIsNotNone(row)
        self.assertEqual(row['readiness'], 'blocked', row)
        self.assertIn("calibrat", (row['blocked_reason'] or '').lower(), row)

    def test_start_work_with_no_machine_chosen_is_refused_when_no_eligible_machine_can_run(self):
        from Tracker.services.mes.gates import GateCode, StartRefused
        from Tracker.services.mes.lifecycle import start_execution
        from Tracker.services.mes.parts import open_visit
        self._release()
        self._lapse()
        visit = open_visit(tenant=self.tenant_a, part=self.unit, step=self.machine_step)
        with self._now(_at(5, 6, 5)):
            with self.assertRaises(StartRefused) as caught:
                start_execution(visit, self.ann)
        self.assertTrue(any(b.code == GateCode.EQUIPMENT_DOWN for b in caught.exception.blockers),
                        [b.message for b in caught.exception.blockers])
