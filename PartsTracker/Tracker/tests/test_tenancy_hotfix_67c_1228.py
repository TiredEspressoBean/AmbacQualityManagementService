"""Security hotfix 67c: the AI query returns and filters only curated fields, never a
credential or platform right; the LLM key goes only to an admin's API token; no User
serializer writes platform rights, and only the person changes their own email; an API
request that resolved no tenant is refused and judged in no tenant, never the home one."""
import importlib
import inspect
import pkgutil

from django.contrib.auth import get_user_model
from rest_framework import serializers
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from Tracker.models import TenantMembership
from Tracker.services.core.user import add_user_to_tenant_group
from Tracker.tests.base import TenantTestCase

PASSWORD = "Pass-1234-long"


def _user(tenant, name, **extra):
    """A user homed in `tenant` with an active membership there."""
    user = get_user_model().objects.create_user(
        username=name, email=f"{name}@hf.test", password=PASSWORD, tenant=tenant, **extra)
    TenantMembership.objects.update_or_create(
        user=user, tenant=tenant, defaults={"status": TenantMembership.Status.ACTIVE})
    return user


class AiQueryFieldTests(TenantTestCase):
    URL = "/api/ai/query/execute_read_only/"

    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ["view_user", "view_orders", "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)

    def _post(self, body):
        return self.client.post(self.URL, body, format="json")

    def test_a_user_query_returns_no_credential(self):
        r = self._post({"model": "User"})
        self.assertEqual(r.status_code, 200, r.content)
        for row in r.json()["results"]:
            self.assertNotIn("password", row)
            self.assertNotIn("is_superuser", row)
            self.assertNotIn("citizenship", row)

    def test_asking_for_the_password_is_refused(self):
        self.assertEqual(self._post({"model": "User", "fields": ["password"]}).status_code, 400)

    def test_filtering_on_the_password_is_refused(self):
        self.assertEqual(self._post({"model": "User",
                                     "filters": {"password__startswith": "pbkdf2"}}).status_code, 400)
        self.assertEqual(self._post({"model": "Orders",
                                     "filters": {"customer__password__startswith": "p"}}).status_code, 400)

    def test_a_field_off_the_list_is_refused(self):
        self.assertEqual(self._post({"model": "User", "fields": ["user_type"]}).status_code, 400)

    def test_a_portal_customer_cant_query_users(self):
        customer = _user(self.tenant_a, "hfportal")
        self.grant_tenant_permissions(customer, self.tenant_a, ["view_orders"])
        self.authenticate_as(customer, self.tenant_a)
        self.assertEqual(self._post({"model": "User"}).status_code, 403)

    def test_a_bad_limit_is_a_400(self):
        self.assertEqual(self._post({"model": "Orders", "limit": "lots"}).status_code, 400)

    def test_no_allowed_list_names_a_denied_field(self):
        from Tracker.ai_viewsets import QueryViewSet, _is_denied_field
        named = [(m, f) for m, fields in QueryViewSet.ALLOWED_MODELS.items()
                 for f in fields if _is_denied_field(f)]
        named += [(m, r) for m, rels in QueryViewSet.ALLOWED_RELATIONSHIPS.items()
                  for r in rels if any(_is_denied_field(p) for p in r.split("__"))]
        self.assertFalse(named, named)


class LlmConfigTests(TenantTestCase):
    URL = "/api/ai/llm/config/"

    def setUp(self):
        super().setUp()
        self.admin = _user(self.tenant_a, "hfllmadmin")
        add_user_to_tenant_group(self.admin, "Tenant Admin", tenant=self.tenant_a)
        self.member = _user(self.tenant_a, "hfllmmember")
        TenantMembership.objects.update_or_create(
            user=self.member, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.ACTIVE})

    def _token_client(self, user):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}",
                      HTTP_X_TENANT_ID=str(self.tenant_a.id))
        return c

    def test_a_session_is_refused(self):
        c = APIClient()
        self.assertTrue(c.login(username=self.admin.username, password=PASSWORD))
        r = c.get(self.URL, HTTP_X_TENANT_ID=str(self.tenant_a.id))
        self.assertIn(r.status_code, (401, 403), r.content)

    def test_only_an_admin_token_reads_it(self):
        self.assertEqual(self._token_client(self.member).get(self.URL).status_code, 403)
        self.assertEqual(self._token_client(self.admin).get(self.URL).status_code, 200)


class UserSerializerTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ["view_user", "change_user", "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)

    def test_no_one_makes_themselves_platform_staff(self):
        r = self.client.patch(f"/api/Customers/{self.user_a.id}/", {"is_staff": True}, format="json")
        self.assertIn(r.status_code, (200, 400), r.content)
        self.user_a.refresh_from_db()
        self.assertFalse(self.user_a.is_staff)

    def test_another_members_email_is_theirs(self):
        other = _user(self.tenant_a, "hfother")
        TenantMembership.objects.update_or_create(
            user=other, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.ACTIVE})
        r = self.client.patch(f"/api/Customers/{other.id}/", {"email": "taken@evil.test"}, format="json")
        other.refresh_from_db()
        self.assertEqual(other.email, "hfother@hf.test", r.content)

    def test_no_user_serializer_writes_platform_rights(self):
        import Tracker.serializers as pkg
        User = get_user_model()
        writable = []
        for info in pkgutil.walk_packages(pkg.__path__, pkg.__name__ + "."):
            module = importlib.import_module(info.name)
            for _name, cls in inspect.getmembers(module, inspect.isclass):
                meta = getattr(cls, "Meta", None)
                if not (issubclass(cls, serializers.ModelSerializer) and meta
                        and getattr(meta, "model", None) is User):
                    continue
                fields = cls(context={}).fields
                writable += [f"{cls.__name__}.{f}" for f in
                             ("is_staff", "is_superuser", "is_active", "user_permissions", "groups")
                             if f in fields and not fields[f].read_only]
        self.assertFalse(writable, writable)


class NoTenantTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.gone = _user(self.tenant_a, "hfgone")
        add_user_to_tenant_group(self.gone, "Tenant Admin", tenant=self.tenant_a)
        TenantMembership.objects.update_or_create(
            user=self.gone, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.SUSPENDED})

    def test_a_member_of_no_tenant_is_refused(self):
        c = APIClient()
        c.force_authenticate(self.gone)
        self.assertEqual(c.get("/api/User/").status_code, 403)

    def test_an_api_request_with_no_tenant_isnt_judged_at_home(self):
        self.gone._current_tenant = None
        self.gone._tenant_from_request = True
        self.assertFalse(self.gone.has_tenant_perm("change_tenantgroup"))
        del self.gone._tenant_from_request
        self.assertTrue(self.gone.has_tenant_perm("change_tenantgroup"))  # outside a request
