from django.test import TestCase
from django.db import connections
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from Tracker.utils.tenant_context import (
    set_current_tenant_id,
    reset_current_tenant,
)


class VectorTestCase(TestCase):
    """
    Custom TestCase that ensures pgvector extension is available.
    Use this as the base class for any tests that depend on vector fields.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Ensure vector extension exists in test database
        with connections['default'].cursor() as cursor:
            try:
                cursor.execute('CREATE EXTENSION IF NOT EXISTS vector')
            except Exception as e:
                print(f"Warning: Could not create vector extension: {e}")
                # Tests will be skipped via @skipIf decorator if extension unavailable


class TenantContextMixin:
    """Mixin for tests that need the tenant ContextVar set for SecureModel queries.

    SecureManager.get_queryset() raises TenantContextRequired when the ContextVar
    is unset. Tests that create their own tenants in setUp / setUpTestData need
    to set the ContextVar after creation. Use this mixin (alongside
    VectorTestCase) when you don't want TenantTestCase's full fixture (which
    creates its own tenants/users).

    Two usage modes:

    Per-test (setUp):
        class MyTest(TenantContextMixin, VectorTestCase):
            def setUp(self):
                super().setUp()
                self.tenant = Tenant.objects.create(...)
                self.set_tenant_context(self.tenant)
                # ... rest of setUp can now query SecureModels

    Per-class (setUpTestData) — when fixtures don't change between tests:
        class MyTest(TenantContextMixin, VectorTestCase):
            @classmethod
            def setUpTestData(cls):
                cls.tenant = Tenant.objects.create(...)
                cls.set_tenant_context_class(cls.tenant)
                cls.foo = Foo.objects.create(...)
    """

    def set_tenant_context(self, tenant):
        """Set tenant ContextVar for the duration of the test. Idempotent."""
        from Tracker.utils.tenant_context import set_current_tenant_id, reset_current_tenant
        prior = getattr(self, '_tenant_cv_token', None)
        if prior is not None:
            reset_current_tenant(prior)
        self._tenant_cv_token = set_current_tenant_id(tenant.id if tenant else None)

    @classmethod
    def set_tenant_context_class(cls, tenant):
        """Set tenant ContextVar at class scope (for use in setUpTestData)."""
        from Tracker.utils.tenant_context import set_current_tenant_id, reset_current_tenant
        prior = getattr(cls, '_tenant_cv_token_class', None)
        if prior is not None:
            reset_current_tenant(prior)
        cls._tenant_cv_token_class = set_current_tenant_id(tenant.id if tenant else None)

    def tearDown(self):
        from Tracker.utils.tenant_context import reset_current_tenant
        token = getattr(self, '_tenant_cv_token', None)
        if token is not None:
            reset_current_tenant(token)
            self._tenant_cv_token = None
        super().tearDown()

    @classmethod
    def tearDownClass(cls):
        from Tracker.utils.tenant_context import reset_current_tenant
        token = getattr(cls, '_tenant_cv_token_class', None)
        if token is not None:
            reset_current_tenant(token)
            cls._tenant_cv_token_class = None
        super().tearDownClass()


class TenantTestCase(VectorTestCase):
    """
    Base TestCase for multi-tenancy tests.

    Provides:
    - Two pre-created tenants (tenant_a, tenant_b)
    - Users for each tenant (user_a, user_b)
    - A superuser without tenant
    - API client with helper methods for tenant context

    Usage:
        class MyTenantTest(TenantTestCase):
            def test_something(self):
                self.authenticate_as(self.user_a, self.tenant_a)
                response = self.client.get('/api/Orders/')
                ...
    """

    @classmethod
    def setUpTestData(cls):
        """Build the shared tenant/user fixtures once per class.

        setUpTestData runs inside a class-level transaction that's rolled
        back to a savepoint after each test, so the (expensive) tenant
        seeding fires once per class instead of once per test method.
        Django isolates these cls.* instances per-test (copy-on-access), so
        a test mutating self.user_a doesn't bleed into the next.

        Only static data lives here. The per-test ContextVar and API client
        are runtime state and stay in setUp().
        """
        super().setUpTestData()
        from Tracker.models import Tenant

        # Tenant itself is not a SecureModel, so its default manager does
        # not auto-scope. Create tenants first so we have an id to set the
        # ContextVar to.
        cls.tenant_a = Tenant.objects.create(
            name="Tenant A",
            slug="tenant-a",
            tier="PRO"
        )
        cls.tenant_b = Tenant.objects.create(
            name="Tenant B",
            slug="tenant-b",
            tier="STARTER"
        )

        User = get_user_model()

        # Mirror the historical setUp ordering: user creation ran under
        # tenant_a's ContextVar. Set it for the duration of fixture creation,
        # then reset so it doesn't leak into the per-test ContextVar that
        # setUp establishes.
        token = set_current_tenant_id(cls.tenant_a.id)
        try:
            cls.user_a = User.objects.create_user(
                username='user_a',
                email='user_a@tenant-a.com',
                password='testpass123',
                tenant=cls.tenant_a
            )
            cls.user_b = User.objects.create_user(
                username='user_b',
                email='user_b@tenant-b.com',
                password='testpass123',
                tenant=cls.tenant_b
            )
            # Create superuser (no tenant)
            cls.superuser = User.objects.create_superuser(
                username='admin',
                email='admin@example.com',
                password='adminpass123'
            )
        finally:
            reset_current_tenant(token)

    def setUp(self):
        super().setUp()
        # Per-test runtime state (not data): point the ContextVar at tenant_a
        # so SecureManager queries auto-scope there. Tests needing tenant_b
        # call self.switch_tenant_context(self.tenant_b). Each test also gets
        # a fresh API client.
        self._tenant_cv_token = set_current_tenant_id(self.tenant_a.id)
        self.client = APIClient()

    def tearDown(self):
        # Reset the tenant ContextVar so it doesn't leak into the next
        # test. Using a per-test token keeps nested contexts safe.
        token = getattr(self, '_tenant_cv_token', None)
        if token is not None:
            reset_current_tenant(token)
            self._tenant_cv_token = None
        super().tearDown()

    def switch_tenant_context(self, tenant):
        """Switch the ContextVar to a different tenant mid-test. Returns
        a token the caller can pass to reset_current_tenant if they want
        to revert. Useful when a test needs to query as tenant_b after
        setUp established tenant_a as default."""
        return set_current_tenant_id(tenant.id if tenant else None)

    def authenticate_as(self, user, tenant=None):
        """
        Authenticate the API client as a user with optional tenant context.

        Args:
            user: The user to authenticate as
            tenant: Optional tenant to set in X-Tenant-ID header.
                    If None, uses user's tenant.
        """
        self.client.force_authenticate(user=user)
        tenant = tenant or getattr(user, 'tenant', None)
        if tenant:
            self.client.credentials(HTTP_X_TENANT_ID=str(tenant.id))
        else:
            # Clear tenant header
            self.client.credentials()

    def authenticate_superuser(self, tenant=None):
        """
        Authenticate as superuser with optional tenant filter.

        Args:
            tenant: Optional tenant to filter results (superusers see all by default)
        """
        self.client.force_authenticate(user=self.superuser)
        if tenant:
            self.client.credentials(HTTP_X_TENANT_ID=str(tenant.id))

    def create_for_tenant(self, model_class, tenant, **kwargs):
        """
        Helper to create a model instance for a specific tenant.

        Uses `unscoped` so the create succeeds regardless of which tenant
        the test's ContextVar currently points at. The caller specifies
        the owning tenant explicitly via the `tenant` argument.

        Args:
            model_class: The Django model class
            tenant: The tenant to assign
            **kwargs: Fields for the model

        Returns:
            The created model instance
        """
        manager = getattr(model_class, 'unscoped', model_class.objects)
        return manager.create(tenant=tenant, **kwargs)

    def grant_tenant_permissions(self, user, tenant, permissions):
        """
        Grant permissions to a user within a tenant by creating a TenantGroup.

        Creates a test group with the specified permissions and assigns the user.

        Args:
            user: The user to grant permissions to
            tenant: The tenant context
            permissions: List of permission codenames (e.g., ['view_orders', 'add_orders'])

        Returns:
            The created TenantGroup
        """
        from django.contrib.auth.models import Permission
        from Tracker.models import TenantGroup, UserRole

        # Create a test group for this user
        group = TenantGroup.objects.create(
            tenant=tenant,
            name=f"TestGroup_{user.username}_{tenant.slug}",
            description="Test group for permission testing",
            is_custom=True
        )

        # Add permissions
        perms = Permission.objects.filter(codename__in=permissions)
        group.permissions.add(*perms)

        # Assign user to group
        UserRole.objects.create(user=user, group=group)

        # Clear permission cache
        from django.core.cache import cache
        cache.delete(f'user_{user.id}_tenant_{tenant.id}_perms')

        return group

    def grant_full_staff_access(self, user, tenant):
        """
        Grant a user full staff access within a tenant.

        Includes full_tenant_access and common CRUD permissions.

        Args:
            user: The user to grant access to
            tenant: The tenant context

        Returns:
            The created TenantGroup
        """
        staff_permissions = [
            'full_tenant_access',
            # Orders
            'view_orders', 'add_orders', 'change_orders', 'delete_orders',
            # Parts
            'view_parts', 'add_parts', 'change_parts', 'delete_parts',
            # Companies
            'view_companies', 'add_companies', 'change_companies', 'delete_companies',
            # PartTypes
            'view_parttypes', 'add_parttypes', 'change_parttypes', 'delete_parttypes',
            # WorkOrders
            'view_workorder', 'add_workorder', 'change_workorder', 'delete_workorder',
        ]
        return self.grant_tenant_permissions(user, tenant, staff_permissions)


# What a disposition fixture used to carry that is its NCR's now (the header: what is
# wrong, how bad, the containment) — and the load it covered.
_NCR_HEADER_FIELDS = ('severity', 'description', 'containment_action', 'containment_completed_at',
                      'containment_completed_by', 'containment_performed_by', 'batch_execution')


def make_disposition(*, decided=True, **fields):
    """A disposition fixture under an NCR, as the product makes every one: the NCR given
    (`ncr=`), else a new one. Header kwargs (severity, description, containment_*,
    batch_execution) go on the NCR.

    A material lot's disposition with a type is DECIDED by default — someone authorised
    it, as every real decision records (lot_reject, decide_disposition). Without an
    authoriser it is a whole-lot reject request waiting on the lot
    (QuarantineDisposition.is_decided); pass `decided=False` for one of those."""
    from Tracker.models import NCR, QuarantineDisposition
    lot = fields.get('material_lot')
    if (decided and fields.get('disposition_type') and (lot is not None or fields.get('material_lot_id'))
            and 'decision_authorized_by' not in fields and 'decision_authorized_by_id' not in fields):
        from django.contrib.auth import get_user_model
        tenant = fields.get('tenant') or getattr(lot, 'tenant', None)
        fields['decision_authorized_by'] = (get_user_model().objects.filter(tenant=tenant)
                                            .order_by('pk').first())
    header = {k: fields.pop(k) for k in _NCR_HEADER_FIELDS if k in fields}
    ncr = fields.pop('ncr', None)
    if ncr is None:
        tenant = fields.get('tenant')
        ncr = (NCR.unscoped.create(tenant=tenant, step=fields.get('step'), **header) if tenant is not None
               else NCR.objects.create(step=fields.get('step'), **header))
    elif header:
        for k, v in header.items():
            setattr(ncr, k, v)
        ncr.save()
    return QuarantineDisposition.unscoped.create(ncr=ncr, **fields)
