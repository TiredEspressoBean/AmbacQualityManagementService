"""
Tenant middleware for multi-tenancy support.

Resolves the current tenant from the request and makes it available
throughout the request lifecycle.

Behavior varies by DEPLOYMENT_MODE:
- saas: Full resolution (header -> subdomain -> user)
- dedicated: Always use DEFAULT_TENANT_SLUG

Response Headers:
- X-Tenant-Context: slug of the resolved tenant (for debugging)
- X-Tenant-Source: how the tenant was resolved (header/subdomain/user/default)
"""

import logging
from django.db import connection
from django.http import Http404, JsonResponse
from django.conf import settings

logger = logging.getLogger(__name__)


class TenantResolutionError(Exception):
    """Raised when tenant resolution fails in a way that should block the request."""
    pass


class TenantMiddleware:
    """
    Middleware that resolves tenant from request and sets up tenant context.

    In SaaS mode, resolution order:
    1. X-Tenant-ID header (for API clients, testing)
    2. Session active_tenant_id (set by tenant switcher)
    3. Subdomain (acme.example.com -> tenant slug "acme")
    4. User's default tenant (if authenticated)

    In dedicated/demo mode:
    - Directly use the configured default/demo tenant

    Also sets up PostgreSQL RLS context for database-level isolation.
    """

    # Paths that don't require tenant context (auth, health checks, admin)
    TENANT_EXEMPT_PATHS = [
        '/health/',
        '/ready/',
        '/api/health/',
        '/auth/',
        '/djangoadmin/',  # Django's admin (moved off /admin/, the app's pages)
        '/accounts/',
        '/__reload__/',
        '/api/schema/',
        '/static/',
        '/media/',
    ]

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from Tracker.utils.tenant_context import (
            set_current_tenant_id,
            reset_current_tenant,
        )

        # Skip tenant resolution for exempt paths
        if self._is_exempt_path(request.path):
            request.tenant = None
            request.tenant_source = None
            return self.get_response(request)

        # Resolve tenant based on deployment mode
        try:
            tenant, source = self._resolve_tenant(request)
        except TenantResolutionError as e:
            # Explicit tenant request that user cannot access - return 403
            return JsonResponse(
                {
                    'detail': str(e),
                    'code': 'tenant_access_denied',
                },
                status=403
            )

        request.tenant = tenant
        request.tenant_source = source  # 'header', 'subdomain', 'user', 'default', or None

        # Add deployment mode info to request for convenience
        request.deployment_mode = getattr(settings, 'DEPLOYMENT_MODE', 'dedicated')
        request.is_demo = tenant.is_demo if tenant else False

        # Set tenant context on user for permission checks
        if request.user.is_authenticated:
            request.user._current_tenant = tenant

        # Set up RLS context if tenant resolved and RLS is enabled
        if tenant and getattr(settings, 'ENABLE_RLS', False):
            self._set_rls_context(tenant)

        # Set the application-layer tenant ContextVar for this request.
        # Phase 2a lands this without consuming it; Phase 2b will have
        # SecureManager.get_queryset() read this and auto-scope. We set it
        # in every request (even when tenant is None) so teardown is
        # symmetric and we never leak context to a subsequent request.
        cv_token = set_current_tenant_id(tenant.id if tenant else None)

        try:
            response = self.get_response(request)
        finally:
            reset_current_tenant(cv_token)

        # Add tenant context headers to response for debugging/transparency
        # Only add headers if response supports it (has __setitem__)
        if tenant and hasattr(response, '__setitem__'):
            response['X-Tenant-Context'] = tenant.slug
            response['X-Tenant-Source'] = source or 'unknown'

        return response

    def _is_exempt_path(self, path):
        """Check if path is exempt from tenant requirement."""
        return any(path.startswith(exempt) for exempt in self.TENANT_EXEMPT_PATHS)

    def _resolve_tenant(self, request):
        """
        Resolve tenant from request using multiple strategies.

        In dedicated mode, always returns the default tenant.
        In SaaS mode, uses header -> session -> subdomain -> user fallback.

        Returns:
            Tuple of (Tenant instance or None, source string or None)
            Source is one of: 'header', 'session', 'subdomain', 'user', 'default', None

        Raises:
            TenantResolutionError: If user explicitly requests a tenant via header
                                   that they don't have access to. This prevents
                                   silent fallback that could mask client bugs.
        """
        from Tracker.models import Tenant

        # Dedicated mode: always the configured default tenant — and still only for an
        # active member of it: a removed (suspended) user loses access on-prem too.
        if getattr(settings, 'DEDICATED_MODE', False):
            tenant = self._get_default_tenant()
            if request.user.is_authenticated and not self._user_can_access_tenant(request.user, tenant):
                raise TenantResolutionError("Your access to this organisation has been removed.")
            return tenant, 'default'

        # SaaS mode: full resolution

        # 1. Check X-Tenant-ID header (useful for API clients and testing)
        tenant_header = request.headers.get('X-Tenant-ID')
        if tenant_header:
            tenant = self._get_tenant_by_id_or_slug(tenant_header)
            if tenant is None:
                # Header specified but tenant not found - fail explicitly
                raise TenantResolutionError(
                    f"Tenant '{tenant_header}' not found or inactive. "
                    f"Check the X-Tenant-ID header value."
                )

            # Security check: verify user can access this tenant
            # Note: For API clients, authentication may happen after middleware (in DRF views).
            # We trust the header for unauthenticated requests - views will enforce auth.
            # For authenticated users, we verify tenant access.
            if request.user.is_authenticated and not self._user_can_access_tenant(request.user, tenant):
                logger.warning(
                    f"User {request.user.username} "
                    f"attempted to access tenant {tenant.slug} without permission"
                )
                # Fail explicitly instead of silent fallback
                raise TenantResolutionError(
                    f"Access denied to tenant '{tenant.slug}'. "
                    f"You don't have permission to access this tenant."
                )

            logger.debug(f"Tenant resolved from header: {tenant.slug}")
            return tenant, 'header'

        # 2. Check session (set by SwitchTenantView)
        if request.user.is_authenticated and hasattr(request, 'session'):
            session_tenant_id = request.session.get('active_tenant_id')
            if session_tenant_id:
                tenant = self._get_tenant_by_id_or_slug(session_tenant_id)
                if tenant and self._user_can_access_tenant(request.user, tenant):
                    logger.debug(f"Tenant resolved from session: {tenant.slug}")
                    return tenant, 'session'

        # 3. Check subdomain
        tenant = self._get_tenant_from_subdomain(request)
        if tenant:
            logger.debug(f"Tenant resolved from subdomain: {tenant.slug}")
            return tenant, 'subdomain'

        # 4. Fall back to a tenant the user is an active member of: their home tenant
        # first, else another — never one they're suspended in. Suspended at home, they
        # reach the tenants they're still active in (UserTenants / SwitchTenant work), or
        # none, instead of being refused everywhere.
        if request.user.is_authenticated:
            tenant = self._fallback_tenant(request.user)
            if tenant is not None:
                logger.debug(f"Tenant resolved from user: {tenant.slug}")
                return tenant, 'user'

        # No tenant resolved - this is OK for some paths
        logger.debug("No tenant resolved for request")
        return None, None

    def _fallback_tenant(self, user):
        """The tenant an authenticated request with no tenant named lands in: the user's
        home tenant while they're an active member there and it is open (ACTIVE / TRIAL),
        else the first open tenant they're an active member of, else None. A suspended
        home tenant stranded a consultant there (user go, 12/28)."""
        from Tracker.models import Tenant, TenantMembership
        open_statuses = (Tenant.Status.ACTIVE, Tenant.Status.TRIAL)
        home = getattr(user, 'tenant', None)
        if home is not None and home.is_active and home.status in open_statuses \
                and self._user_can_access_tenant(user, home):
            return home
        ids = (TenantMembership.objects.filter(  # tenant-safe: the user's own memberships
            user=user, status=TenantMembership.Status.ACTIVE).values('tenant_id'))
        return (Tenant.objects.filter(id__in=ids, is_active=True, status__in=open_statuses)
                .order_by('name').first())

    def _get_default_tenant(self):
        """
        Resolve the default tenant for dedicated mode.

        Returns a fresh `Tenant` instance per request. We used to cache
        the model object on the middleware instance, but Django
        middleware lives for the worker's lifetime — so any mutation
        to the tenant row (slug rename, branding update, status flip)
        wouldn't surface until gunicorn cycled. A single indexed
        lookup on a 1-row table is cheap; not worth the staleness.

        Resolution order:
        1. By configured `DEFAULT_TENANT_SLUG`.
        2. If that misses AND exactly one Tenant exists in the DB,
           use it — covers the case where an admin renamed the slug
           but forgot to update the env. Logs a warning so the drift
           is visible.
        3. Otherwise `get_or_create` with the configured slug — the
           cold-start path that auto-bootstraps a brand-new install.
        """
        from Tracker.models import Tenant

        slug = getattr(settings, 'DEFAULT_TENANT_SLUG', 'default')
        name = getattr(settings, 'DEFAULT_TENANT_NAME', 'My Company')

        tenant = Tenant.objects.filter(slug=slug).first()
        if tenant is not None:
            return tenant

        existing = list(Tenant.objects.all()[:2])
        if len(existing) == 1:
            sole = existing[0]
            logger.warning(
                "DEFAULT_TENANT_SLUG=%r doesn't match the sole tenant in the DB "
                "(slug=%r). Falling back to that tenant - update the env to "
                "match so cold-start auto-create doesn't fork the data later.",
                slug, sole.slug,
            )
            return sole

        tenant, created = Tenant.objects.get_or_create(
            slug=slug,
            defaults={
                'name': name,
                'tier': Tenant.Tier.PRO,
                'status': Tenant.Status.ACTIVE,
                'is_active': True,
                'is_demo': False,
            },
        )
        if created:
            logger.info(f"Auto-created default tenant: {tenant.slug} (dedicated mode)")
        return tenant

    def _get_tenant_by_id_or_slug(self, identifier):
        """Get tenant by ID (UUID) or slug."""
        from Tracker.models import Tenant
        import uuid

        try:
            # Try as UUID first
            tenant_id = uuid.UUID(identifier)
            return Tenant.objects.filter(id=tenant_id, is_active=True).first()
        except (ValueError, TypeError):
            # Try as slug
            return Tenant.objects.filter(slug=identifier, is_active=True).first()

    def _user_can_access_tenant(self, user, tenant):
        """
        Check if user is allowed to access the specified tenant.

        Delegates to the per-tenant membership service (the single source of
        truth, shared with the DRF auth classes): superusers/staff bypass,
        otherwise an ACTIVE TenantMembership is required. A SUSPENDED membership
        denies access even to the user's home tenant.

        Returns True if access is allowed, False otherwise.
        """
        # Anonymous users cannot use header to select tenant
        if not user.is_authenticated:
            return False

        from Tracker.services.core.tenant_membership import user_is_tenant_member
        return user_is_tenant_member(user, tenant)

    def _get_tenant_from_subdomain(self, request):
        """Extract tenant from subdomain."""
        from Tracker.models import Tenant

        host = request.get_host().split(':')[0]  # Remove port if present

        # Get base domain from settings (e.g., "example.com")
        base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', None)

        if base_domain and host.endswith(base_domain):
            # Extract subdomain: "acme.example.com" -> "acme"
            subdomain = host[:-len(base_domain)].rstrip('.')
            # Skip reserved/infra subdomains (www, api, ...) — shared source of
            # truth with signup validation so the two can't drift.
            from Tracker.services.core.tenant_slug import is_reserved_slug
            if subdomain and not is_reserved_slug(subdomain):
                return Tenant.objects.filter(slug=subdomain, is_active=True).first()

        # For local development without subdomains
        if settings.DEBUG:
            # In debug mode, check query param for easy testing
            tenant_slug = request.GET.get('_tenant')
            if tenant_slug:
                return Tenant.objects.filter(slug=tenant_slug, is_active=True).first()

        return None

    def _set_rls_context(self, tenant):
        """
        Set PostgreSQL session variable for Row-Level Security.

        This requires ATOMIC_REQUESTS=True and a non-superuser database role.

        When ENABLE_RLS=True, failures will raise an exception to prevent
        requests from proceeding without tenant isolation.
        """
        try:
            with connection.cursor() as cursor:
                # SET LOCAL only lasts for the current transaction
                cursor.execute(
                    "SET LOCAL app.current_tenant_id = %s",
                    [str(tenant.id)]
                )
        except Exception as e:
            logger.error(f"Failed to set RLS context for tenant {tenant.slug}: {e}")
            # ENABLE_RLS=True means strict enforcement - fail the request
            raise RuntimeError(
                f"RLS context setup failed. Request blocked to prevent "
                f"cross-tenant data access. Error: {e}"
            ) from e


class TenantStatusMiddleware:
    """
    Middleware that blocks requests for suspended or inactive tenants.

    Returns 403 Forbidden if tenant is suspended or pending deletion.
    Use this after TenantMiddleware in the middleware stack.
    """

    # Paths that should work even for suspended tenants (billing, support)
    SUSPENSION_EXEMPT_PATHS = [
        '/api/tenant/current/',  # Need to see why suspended
        '/api/tenant/billing/',  # Need to pay to unsuspend
        '/api/auth/',  # Need to log in to see status
        '/djangoadmin/',  # Django's admin (moved off /admin/, the app's pages)
        # A member whose HOME tenant is suspended lands there by default; listing their
        # organisations and switching to one still active is the way out.
        '/api/user/tenants/',
    ]

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.http import JsonResponse

        tenant = getattr(request, 'tenant', None)

        if tenant and not self._is_tenant_accessible(tenant):
            # Check if path is exempt
            if not any(request.path.startswith(p) for p in self.SUSPENSION_EXEMPT_PATHS):
                logger.warning(f"Blocked request for suspended tenant: {tenant.slug}")
                return JsonResponse(
                    {
                        'detail': f'Tenant is {tenant.status}. Please contact support.',
                        'status': tenant.status,
                        'tenant': tenant.slug,
                    },
                    status=403
                )

        return self.get_response(request)

    def _is_tenant_accessible(self, tenant):
        """Check if tenant is in an accessible state."""
        from Tracker.models import Tenant
        return tenant.status in [Tenant.Status.ACTIVE, Tenant.Status.TRIAL]


class TenantRequiredMiddleware:
    """
    Optional stricter middleware that returns 404 if no tenant is resolved.

    Use this in addition to TenantMiddleware if you want to enforce
    tenant requirement on all non-exempt paths.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Only check after TenantMiddleware has run
        if not hasattr(request, 'tenant'):
            return self.get_response(request)

        # If tenant is None and path is not exempt, return 404
        if request.tenant is None:
            exempt_paths = TenantMiddleware.TENANT_EXEMPT_PATHS
            if not any(request.path.startswith(p) for p in exempt_paths):
                logger.warning(f"No tenant for non-exempt path: {request.path}")
                raise Http404("Tenant not found")

        return self.get_response(request)
