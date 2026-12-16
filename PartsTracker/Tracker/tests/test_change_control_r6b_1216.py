"""Change-control round 6 follow-up — 2026-12-16 (batch 49 follow-up). Failed on 49's code
(2ef23b1c): an order approved before 49 stored its diff's references by row id; 49 reads
them by version-chain root, so the order was refused as changed."""
from unittest import mock

from Tracker.tests.base import TenantTestCase


class StoredDiffReferencesTests(TenantTestCase):

    def test_a_row_id_stored_before_49_compares_by_its_chain_root(self):
        from Tracker.models import WorkCenter
        from Tracker.services.change_control.draft_refresh import changed_since_approval
        wc = WorkCenter.objects.create(tenant=self.tenant_a, name="Bench")
        wc2 = wc.create_new_version(user=self.user_a, change_description="new rate", name="Bench")

        def diff(ref):
            return {"steps": {"modified": {"Op": {"work_center_id": {"from": None, "to": ref}}}}}

        stored = diff(str(wc2.pk))          # approved before 49: the row id it pointed at
        fresh = diff(str(wc.pk))            # 49 reads the same work centre by its root
        with mock.patch("Tracker.services.change_control.diff.compute_process_diff",
                        return_value=fresh):
            self.assertIsNone(changed_since_approval(None, None, stored))

    def test_a_real_change_still_reads_as_one(self):
        from Tracker.models import WorkCenter
        from Tracker.services.change_control.draft_refresh import changed_since_approval
        a = WorkCenter.objects.create(tenant=self.tenant_a, name="Bench A", code="BA")
        b = WorkCenter.objects.create(tenant=self.tenant_a, name="Bench B", code="BB")

        def diff(ref):
            return {"steps": {"modified": {"Op": {"work_center_id": {"from": None, "to": ref}}}}}

        with mock.patch("Tracker.services.change_control.diff.compute_process_diff",
                        return_value=diff(str(b.pk))):
            self.assertIsNotNone(changed_since_approval(None, None, diff(str(a.pk))))
