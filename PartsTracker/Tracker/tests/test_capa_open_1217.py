"""Batch 60 — a cancelled CAPA is over (2026-12-17). Each test failed on the code before
its change (batch 59's, fddf381f): CAPA.computed_status — the status every page shows —
had no CANCELLED branch, so a cancelled CAPA read Open or In progress, and the four
overdue readers (is_overdue, the list's overdue filter, the stats, the hourly reminder)
each spelled "still open" their own way and counted it overdue.
"""
from datetime import timedelta

from django.utils import timezone

from Tracker.models import CAPA, CapaStatus
from Tracker.tests.base import TenantTestCase


class CancelledCapaTests(TenantTestCase):

    def _capa(self, number, status, *, days_late=5):
        return CAPA.objects.create(
            tenant=self.tenant_a, capa_number=number, capa_type="CORRECTIVE",
            severity="MINOR", status=status, problem_statement=f"Fixture {number}",
            assigned_to=self.user_a,
            due_date=timezone.localdate() - timedelta(days=days_late))

    def _as_qa(self):
        # Every CAPA in the tenant, as QA sees them (view_capa alone shows only those
        # tied to the user's own orders).
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ["view_capa", "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)

    def test_a_cancelled_capa_reads_cancelled(self):
        capa = self._capa("CAPA-60-1", CapaStatus.CANCELLED)
        self.assertEqual(capa.computed_status, CapaStatus.CANCELLED)
        annotated = (CAPA.objects.filter(pk=capa.pk)
                     .annotate(s=CAPA.computed_status_annotation()).get().s)
        self.assertEqual(annotated, CapaStatus.CANCELLED)

    def test_a_cancelled_capa_isnt_overdue(self):
        self.assertFalse(self._capa("CAPA-60-2", CapaStatus.CANCELLED).is_overdue())

    def test_the_overdue_list_leaves_it_out(self):
        late = self._capa("CAPA-60-3", CapaStatus.OPEN)
        cancelled = self._capa("CAPA-60-4", CapaStatus.CANCELLED)
        self._as_qa()
        body = self.client.get("/api/CAPAs/?overdue=true").json()
        ids = [r["id"] for r in (body.get("results", body) if isinstance(body, dict) else body)]
        self.assertIn(str(late.id), [str(i) for i in ids])
        self.assertNotIn(str(cancelled.id), [str(i) for i in ids])

    def test_the_stats_dont_count_it_overdue(self):
        self._capa("CAPA-60-5", CapaStatus.CANCELLED)
        self._as_qa()
        stats = self.client.get("/api/CAPAs/stats/").json()
        self.assertEqual(stats["total"], 1)   # it is seen — and not counted overdue
        self.assertEqual(stats["overdue"], 0)
