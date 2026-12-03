"""
Tests for integration viewset permissions and catalog data exposure.

Covers:
- Users without the tenant integration perms are denied
- The tenant integration perms (Tenant Admin, ruling 2026-12-03) grant access;
  platform-staff status alone does not
- Testing / syncing a connection needs change_integrationconfig, not add_
- Catalog endpoint does not leak the raw config JSON
"""

from django.test import TestCase
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework import status

from Tracker.tests.base import TenantTestCase

User = get_user_model()


class IntegrationViewSetPermissionTests(TenantTestCase):
    """Verify that integration endpoints require the tenant integration perms."""

    def test_non_staff_user_denied_list(self):
        """Regular authenticated user gets 403 on integration list."""
        self.authenticate_as(self.user_a)
        response = self.client.get('/api/integrations/')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_non_staff_user_denied_create(self):
        """Regular authenticated user gets 403 on integration create."""
        self.authenticate_as(self.user_a)
        response = self.client.post('/api/integrations/', {
            'provider': 'hubspot',
            'display_name': 'Test',
        })
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_non_staff_user_denied_catalog(self):
        """Regular authenticated user gets 403 on catalog."""
        self.authenticate_as(self.user_a)
        response = self.client.get('/api/integrations/catalog/')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_non_staff_user_denied_sync_logs(self):
        """Regular authenticated user gets 403 on sync logs."""
        self.authenticate_as(self.user_a)
        response = self.client.get('/api/integration-sync-logs/')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_non_staff_user_denied_pipeline_stages(self):
        """Regular authenticated user gets 403 on pipeline stages."""
        self.authenticate_as(self.user_a)
        response = self.client.get('/api/hubspot-pipeline-stages/')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_tenant_integration_perms_allow_list_logs_and_stages(self):
        """The tenant perms open the list, the sync logs and the pipeline stages."""
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_integrationconfig', 'view_integrationsynclog', 'view_hubspotpipelinestage'])
        self.authenticate_as(self.user_a, self.tenant_a)
        for url in ('/api/integrations/', '/api/integration-sync-logs/', '/api/hubspot-pipeline-stages/'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK, url)

    def test_staff_status_reads_but_does_not_configure(self):
        """Platform staff get the support read every view_ perm gives them
        (User.has_tenant_perm), but configuring a tenant's integration is the tenant's."""
        self.user_a.is_staff = True
        self.user_a.save()
        self.authenticate_as(self.user_a)
        self.assertEqual(self.client.get('/api/integrations/').status_code, status.HTTP_200_OK)
        response = self.client.post('/api/integrations/', {'provider': 'hubspot', 'display_name': 'Test'})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_testing_a_connection_needs_change_not_add(self):
        """test_connection is a change to the integration: view + add alone is refused."""
        from integrations.models.config import IntegrationConfig
        config = IntegrationConfig.objects.create(
            tenant=self.tenant_a, provider='hubspot', display_name='HS', is_enabled=True)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_integrationconfig', 'add_integrationconfig'])
        self.authenticate_as(self.user_a, self.tenant_a)
        response = self.client.post(f'/api/integrations/{config.id}/test_connection/')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_tenant_admin_preset_holds_the_integration_perms(self):
        from Tracker.presets import GROUP_PRESETS
        perms = set(GROUP_PRESETS['tenant_admin']['permissions'])
        self.assertTrue({'view_integrationconfig', 'add_integrationconfig',
                         'change_integrationconfig', 'delete_integrationconfig',
                         'view_integrationsynclog', 'view_hubspotpipelinestage'} <= perms)

    def test_superuser_allowed_list(self):
        """Superuser can access integration list."""
        self.authenticate_superuser(self.tenant_a)
        response = self.client.get('/api/integrations/')
        self.assertIn(response.status_code, [status.HTTP_200_OK, status.HTTP_301_MOVED_PERMANENTLY])

    def test_unauthenticated_user_denied(self):
        """Unauthenticated request gets 401/403."""
        response = self.client.get('/api/integrations/')
        self.assertIn(response.status_code, [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ])


class CatalogDataExposureTests(TenantTestCase):
    """Verify the catalog endpoint does not leak sensitive config data."""

    def test_catalog_does_not_include_config_field(self):
        """Catalog entries should not contain the raw 'config' JSON field."""
        from integrations.models.config import IntegrationConfig

        IntegrationConfig.objects.create(
            tenant=self.tenant_a,
            provider='hubspot',
            display_name='Test HubSpot',
            api_key='secret-key-123',
            config={'pipeline_id': 'abc', 'debug_mode': True},
            is_enabled=True,
        )

        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['view_integrationconfig'])
        self.authenticate_as(self.user_a, self.tenant_a)

        response = self.client.get('/api/integrations/catalog/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        for entry in response.json():
            self.assertNotIn(
                'config', entry,
                f"Catalog entry for '{entry.get('provider')}' leaks raw config field"
            )
