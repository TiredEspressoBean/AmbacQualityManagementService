"""N10: direct labour excludes the time a unit is held (ruling 10/29) — on hold by a
person, as the shop-floor scenario covers quarantine. Labour cut only a work order's
holds, so a visit whose unit sat held in the operator's name counted the whole time."""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from Tracker.models import StepExecution, TimeEntry
from Tracker.tests.test_advancement_engine import AdvancementEngineBase, _build_lot

NY = ZoneInfo("America/New_York")


def _at(h, m=0):
    return datetime(2027, 1, 5, h, m, tzinfo=NY)


class HeldLabourTests(AdvancementEngineBase):

    def test_a_hold_mid_visit_is_not_direct_labour(self):
        from Tracker.services.mes.labor_report import operator_hours
        from Tracker.services.mes.part_status import hold_part, release_part
        lot = _build_lot(tenant=self.tenant, user=self.user, part_type=self.part_type, num_steps=2,
                         substeps_override={0: 1, 1: 0}, wo_erp_id="WO-N10")
        part, visit = lot['parts'][0], lot['execs'][0]
        StepExecution.objects.filter(pk=visit.pk).update(assigned_to=self.user, started_at=_at(8))
        TimeEntry.objects.create(tenant=self.tenant, user=self.user, entry_type='SHIFT',
                                 start_time=_at(6), end_time=_at(16))
        with mock.patch("django.utils.timezone.now", return_value=_at(8, 30)):
            hold_part(part, reason="Waiting on a drawing question", user=self.user)
        part.refresh_from_db()
        with mock.patch("django.utils.timezone.now", return_value=_at(9, 30)):
            release_part(part, reason="Answered", user=self.user)
        StepExecution.objects.filter(pk=visit.pk).update(status='COMPLETED', exited_at=_at(10))
        with mock.patch("django.utils.timezone.now", return_value=_at(12)):
            rows = {r['user_id']: r for r in operator_hours(self.tenant, _at(0), _at(12))}
        self.assertAlmostEqual(rows[self.user.id]['direct_hours'], 1.0, places=2,
                               msg="the hour the unit sat on hold counted as direct labour")
