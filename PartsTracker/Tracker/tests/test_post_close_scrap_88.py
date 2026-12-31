"""N12: an ended job covers only the good units it delivered (12/30). A finished unit
scrapped after its job completed leaves the line owing one, so the order is open again —
the ended job's cascade used to return before asking the order."""
from Tracker.models import OrdersStatus, Parts, PartsStatus
from Tracker.tests import test_shop_floor_scenario_1230 as scenario

_at = scenario._at


class PostCloseScrapTests(scenario.ShopFloorScenarioTests):
    test_the_floor_holds_through_a_job = None   # the scenario runs in its own module

    def test_a_finished_unit_scrapped_after_close_reopens_the_order(self):
        from Tracker.services.mes.order_line import plan_order_line
        from Tracker.services.mes.part_status import scrap_part
        from Tracker.services.mes.parts import recheck_work_order_completion
        with self._now(_at(5, 6)):
            wo = plan_order_line(self.line, user=self.lead)
        # Every unit finished (the fixture's shortcut), and the job's ending runs.
        Parts.objects.filter(work_order=wo).update(part_status=PartsStatus.COMPLETED)
        with self._now(_at(6, 12)):
            recheck_work_order_completion(wo)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, OrdersStatus.COMPLETED, "the fixture's order didn't complete")
        unit = Parts.objects.filter(work_order=wo).order_by('ERP_id').last()
        with self._now(_at(6, 13)):
            scrap_part(unit, reason="Dropped at pack-out", user=self.lead)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, OrdersStatus.IN_PROGRESS,
                         f"5 good of 6 after a post-close scrap, the order reads {self.order.order_status}")
