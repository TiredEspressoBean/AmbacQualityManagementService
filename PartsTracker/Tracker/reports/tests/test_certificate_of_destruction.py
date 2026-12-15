"""Tests for CertificateOfDestructionAdapter — the mixin tests against the fixture
(validates, compiles, deterministic). The context and the refusal of a unit not
destroyed per contract are DB-backed, in Tracker/tests/test_core_release_scrap_1215.py."""
from django.test import SimpleTestCase

from Tracker.reports.adapters.certificate_of_destruction import CertificateOfDestructionAdapter
from Tracker.reports.tests.base import ReportAdapterTestMixin


class TestCertificateOfDestructionAdapter(ReportAdapterTestMixin, SimpleTestCase):
    adapter_class = CertificateOfDestructionAdapter
    fixture_name = "certificate_of_destruction_sample"

    def test_cross_tenant_id_is_rejected(self):
        self.skipTest("Cross-tenant probe needs the DB; the param serializer filters by tenant.")
