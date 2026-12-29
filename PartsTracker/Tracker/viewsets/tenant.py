"""
Tenant-related API endpoints.

Provides:
- /api/tenant/current/ - Get current tenant info and deployment mode
- /api/tenant/settings/ - Get/update tenant settings (tenant admin)
- /api/tenants/ - CRUD for platform admins (SaaS mode)
- /api/tenants/signup/ - Self-service tenant creation (SaaS mode)
"""

from drf_spectacular.utils import extend_schema, extend_schema_field, inline_serializer, OpenApiParameter
from drf_spectacular.types import OpenApiTypes
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import api_view, permission_classes, action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import IsAuthenticated, AllowAny, IsAdminUser
from Tracker.throttling import ClientIPScopedRateThrottle

from Tracker.permissions import TenantAccessPermission
from Tracker.permissions import AllowAnyWithTenantAccess
from Tracker.exceptions import TenantContextRequired, TenantAccessDenied, ResourceNotFound
from rest_framework.response import Response
from rest_framework.views import APIView
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import get_random_string
from Tracker.serializers.core import SecureModelMixin

User = get_user_model()


class TenantInfoSerializer(serializers.Serializer):
    """Serializer for current tenant information.

    Public fields (always present): id, name, slug, logo_url, primary_color,
    secondary_color, default_timezone.

    Auth-gated fields (only populated for authenticated callers with tenant
    access): tier, status, trial_ends_at. Unauthenticated callers receive
    null for these.
    """
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    slug = serializers.SlugField(read_only=True)
    logo_url = serializers.CharField(read_only=True, allow_null=True)
    primary_color = serializers.CharField(read_only=True, allow_null=True)
    secondary_color = serializers.CharField(read_only=True, allow_null=True)
    tagline = serializers.CharField(read_only=True, allow_null=True)
    default_timezone = serializers.CharField(read_only=True)
    tier = serializers.CharField(read_only=True, allow_null=True)
    status = serializers.CharField(read_only=True, allow_null=True)
    trial_ends_at = serializers.DateTimeField(read_only=True, allow_null=True)
    change_control_mode = serializers.CharField(read_only=True, allow_null=True)
    is_demo = serializers.BooleanField(read_only=True)


class DeploymentInfoSerializer(serializers.Serializer):
    """Serializer for deployment mode information."""
    mode = serializers.ChoiceField(choices=['saas', 'dedicated'], read_only=True)
    is_saas = serializers.BooleanField(read_only=True)
    is_dedicated = serializers.BooleanField(read_only=True)


class CurrentTenantResponseSerializer(serializers.Serializer):
    """Response serializer for /api/tenant/current/."""
    tenant = TenantInfoSerializer(read_only=True, allow_null=True)
    deployment = DeploymentInfoSerializer(read_only=True)
    features = serializers.DictField(read_only=True)
    limits = serializers.DictField(read_only=True, allow_null=True)
    user = serializers.DictField(read_only=True, allow_null=True)


class CurrentTenantView(APIView):
    """
    Get current tenant information and deployment mode.

    This endpoint is used by the frontend to:
    - Determine which UI elements to show based on deployment mode
    - Get tenant branding (logo, colors)
    - Check feature flags and limits
    - Display tenant name in header

    Authentication is optional - unauthenticated requests get deployment info only.
    Authenticated users trying to access other tenants will be blocked.
    """
    permission_classes = [AllowAnyWithTenantAccess]

    @extend_schema(responses={200: CurrentTenantResponseSerializer})
    def get(self, request):
        tenant = getattr(request, 'tenant', None)
        user = request.user if request.user.is_authenticated else None

        # Deployment info (always available)
        deployment = {
            'mode': getattr(django_settings, 'DEPLOYMENT_MODE', 'dedicated'),
            'is_saas': getattr(django_settings, 'SAAS_MODE', False),
            'is_dedicated': getattr(django_settings, 'DEDICATED_MODE', True),
        }

        # Tenant info (if resolved)
        tenant_info = None
        if tenant:
            branding = tenant.settings.get('branding', {})
            # Prefer logo field over branding.logo_url
            logo_url = None
            if tenant.logo:
                logo_url = request.build_absolute_uri(tenant.logo.url)
            elif branding.get('logo_url'):
                logo_url = branding.get('logo_url')

            tenant_info = {
                'id': str(tenant.id),
                'name': tenant.name,
                'slug': tenant.slug,
                'logo_url': logo_url,
                'primary_color': branding.get('primary_color'),
                'secondary_color': branding.get('secondary_color'),
                'tagline': branding.get('tagline') or None,
                'default_timezone': tenant.default_timezone,
                # Auth-gated: only expose plan/status/trial metadata to
                # authenticated callers. Unauthenticated (pre-login) callers
                # get branding only to prevent leaking business info via
                # X-Tenant-ID probing.
                'tier': tenant.tier if user else None,
                'status': tenant.status if user else None,
                'trial_ends_at': (
                    tenant.trial_ends_at.isoformat()
                    if user and tenant.trial_ends_at else None
                ),
                # Auth-gated like tier/status — the mode hints at the
                # org's regulatory posture, which shouldn't leak to
                # unauthenticated X-Tenant-ID probes.
                'change_control_mode': tenant.change_control_mode if user else None,
                'is_demo': tenant.is_demo,
            }

        # Features based on tier (simplified for now)
        features = self._get_features(tenant)

        # Limits based on tier (simplified for now)
        limits = self._get_limits(tenant)

        # User info (if authenticated)
        user_info = None
        if user:
            user_info = {
                'id': str(user.id),
                'email': user.email,
                'name': user.get_full_name() or user.email,
                'is_staff': user.is_staff,
                # Tenant-scoped roles for the current tenant. (Was
                # `user.groups` — the global auth.Group set — which is never
                # populated, so it always returned []. Permissions/roles live
                # on TenantGroup via UserRole.)
                'groups': list(user.get_tenant_group_names(tenant)),
            }

        return Response({
            'tenant': tenant_info,
            'deployment': deployment,
            'features': features,
            'limits': limits,
            'user': user_info,
        })

    def _get_features(self, tenant):
        """Get feature flags for the tenant."""
        # Default features (all enabled for now)
        features = {
            'mes_lite': True,
            'quality_reports': True,
            'capa': True,
            'documents': True,
            'approvals': True,
            'spc': True,
            'ai_chat': True,
            'api_access': True,
            'export': True,
            '3d_models': True,
        }

        # Override from tenant settings if present
        if tenant and tenant.settings.get('features'):
            features.update(tenant.settings['features'])

        # Tier-based restrictions (for future use)
        # if tenant and tenant.tier == 'starter':
        #     features['spc'] = False
        #     features['ai_chat'] = False

        return features

    def _get_limits(self, tenant):
        """Get resource limits for the tenant."""
        if not tenant:
            return None

        # Default limits (no limits for now)
        limits = {
            'max_users': None,  # None = unlimited
            'max_storage_gb': None,
            'max_api_calls_per_month': None,
        }

        # Override from tenant settings if present
        if tenant.settings.get('limits'):
            limits.update(tenant.settings['limits'])

        return limits


class TenantSettingsView(APIView):
    """
    Get or update tenant settings.

    Only accessible by tenant admins (users in Admin group).
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: inline_serializer(
            name='TenantSettingsResponse',
            fields={
                'name': serializers.CharField(),
                'tier': serializers.CharField(),
                'status': serializers.CharField(),
                'settings': serializers.DictField(),
                'contact_email': serializers.EmailField(allow_blank=True, allow_null=True),
                'contact_phone': serializers.CharField(allow_blank=True, allow_null=True),
                'website': serializers.URLField(allow_blank=True, allow_null=True),
                'address': serializers.CharField(allow_blank=True, allow_null=True),
                'default_timezone': serializers.CharField(),
                'change_control_mode': serializers.CharField(),
                'receiving_grace_days': serializers.IntegerField(),
                'logo_url': serializers.CharField(allow_null=True),
                'allowed_domains': serializers.ListField(child=serializers.CharField()),
            }
        )}
    )
    def get(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise TenantContextRequired()

        # Check user is tenant admin
        if not self._is_tenant_admin(request.user):
            raise PermissionDenied("Only tenant administrators can access settings.")

        logo_url = None
        if tenant.logo:
            logo_url = request.build_absolute_uri(tenant.logo.url)

        return Response({
            'name': tenant.name,
            'tier': tenant.tier,
            'status': tenant.status,
            'settings': tenant.settings,
            'contact_email': tenant.contact_email or None,
            'contact_phone': tenant.contact_phone or None,
            'website': tenant.website or None,
            'address': tenant.address or None,
            'default_timezone': tenant.default_timezone,
            'change_control_mode': tenant.change_control_mode,
            'receiving_grace_days': tenant.receiving_grace_days,
            'logo_url': logo_url,
            'allowed_domains': tenant.allowed_domains or [],
        })

    @extend_schema(
        request=inline_serializer(
            name='TenantSettingsUpdateRequest',
            fields={
                'name': serializers.CharField(required=False),
                'settings': serializers.DictField(required=False),
                'contact_email': serializers.EmailField(required=False, allow_blank=True, allow_null=True),
                'contact_phone': serializers.CharField(required=False, allow_blank=True, allow_null=True),
                'website': serializers.URLField(required=False, allow_blank=True, allow_null=True),
                'address': serializers.CharField(required=False, allow_blank=True, allow_null=True),
                'default_timezone': serializers.CharField(required=False),
                'change_control_mode': serializers.ChoiceField(
                    choices=['SIMPLIFIED', 'REGULATED'], required=False,
                ),
                'receiving_grace_days': serializers.IntegerField(required=False, min_value=0, max_value=365),
                'allowed_domains': serializers.ListField(child=serializers.CharField(), required=False),
            }
        ),
        responses={200: inline_serializer(
            name='TenantSettingsUpdateResponse',
            fields={
                'name': serializers.CharField(),
                'tier': serializers.CharField(),
                'status': serializers.CharField(),
                'settings': serializers.DictField(),
                'contact_email': serializers.EmailField(allow_blank=True, allow_null=True),
                'contact_phone': serializers.CharField(allow_blank=True, allow_null=True),
                'website': serializers.URLField(allow_blank=True, allow_null=True),
                'address': serializers.CharField(allow_blank=True, allow_null=True),
                'default_timezone': serializers.CharField(),
                'change_control_mode': serializers.CharField(),
                'receiving_grace_days': serializers.IntegerField(),
                'logo_url': serializers.CharField(allow_null=True),
                'allowed_domains': serializers.ListField(child=serializers.CharField()),
            }
        )}
    )
    def patch(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise TenantContextRequired()

        # Check user is tenant admin
        if not self._is_tenant_admin(request.user):
            raise PermissionDenied("Only tenant administrators can modify settings.")

        # Update allowed fields
        if 'name' in request.data:
            name = request.data['name']
            max_len = type(tenant)._meta.get_field('name').max_length
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > max_len:
                raise ValidationError({'name': f"The organisation's name: text, 1 to {max_len} characters."})
            tenant.name = name.strip()

        if 'settings' in request.data:
            # Merge (don't replace entirely) the admin-editable keys only; system and
            # platform keys stay as they are (services/core/tenant_settings).
            from Tracker.services.core.tenant_settings import editable_settings
            tenant.settings.update(editable_settings(request.data['settings']))

        # Update organization fields. The columns are blank-not-null; the client sends
        # null for a cleared field (its generated body schema can't express "" for an
        # email/URL), so null clears.
        if 'contact_email' in request.data:
            tenant.contact_email = request.data['contact_email'] or ''
        if 'contact_phone' in request.data:
            tenant.contact_phone = request.data['contact_phone'] or ''
        if 'website' in request.data:
            tenant.website = request.data['website'] or ''
        if 'address' in request.data:
            tenant.address = request.data['address'] or ''
        if 'default_timezone' in request.data:
            # Validate, because this one is silently forgiving downstream: an unknown
            # zone makes `core.clock.plant_tz` fall back to the server's, so a
            # typo would not error — it would quietly shade the wrong working hours on
            # every board. Better to refuse the save.
            from zoneinfo import available_timezones
            tz_name = request.data['default_timezone']
            if tz_name not in available_timezones():
                return Response(
                    {'detail': f"'{tz_name}' is not a known IANA timezone "
                               f"(e.g. 'America/New_York')."},
                    status=400,
                )
            tenant.default_timezone = tz_name

        if 'change_control_mode' in request.data:
            from Tracker.models import Tenant as TenantModel
            requested_mode = request.data['change_control_mode']
            valid_modes = TenantModel.ChangeControlMode.values
            if requested_mode not in valid_modes:
                return Response(
                    {'detail': f"change_control_mode must be one of {valid_modes}."},
                    status=400,
                )
            tenant.change_control_mode = requested_mode

        if 'receiving_grace_days' in request.data:
            # How long a received lot may wait (held, or for inspection) before it's
            # overdue on "Needs you" — shop practice, so the shop's setting.
            try:
                days = int(request.data['receiving_grace_days'])
            except (TypeError, ValueError):
                days = -1
            if not 0 <= days <= 365:
                return Response({'detail': "receiving_grace_days must be a whole number of days, 0 to 365."},
                                status=400)
            tenant.receiving_grace_days = days

        # Update SSO allowed domains
        if 'allowed_domains' in request.data:
            domains = request.data['allowed_domains']
            if isinstance(domains, list) and all(isinstance(d, str) for d in domains):
                # Normalize domains: lowercase, strip whitespace
                tenant.allowed_domains = [d.strip().lower() for d in domains if d.strip()]
            else:
                raise ValidationError({'allowed_domains': 'Must be a list of domain strings.'})

        tenant.save()

        logo_url = None
        if tenant.logo:
            logo_url = request.build_absolute_uri(tenant.logo.url)

        return Response({
            'name': tenant.name,
            'tier': tenant.tier,
            'status': tenant.status,
            'settings': tenant.settings,
            'contact_email': tenant.contact_email or None,
            'contact_phone': tenant.contact_phone or None,
            'website': tenant.website or None,
            'address': tenant.address or None,
            'default_timezone': tenant.default_timezone,
            'change_control_mode': tenant.change_control_mode,
            'receiving_grace_days': tenant.receiving_grace_days,
            'logo_url': logo_url,
            'allowed_domains': tenant.allowed_domains or [],
        })

    def _is_tenant_admin(self, user):
        """Check if user is a tenant admin via permissions."""
        # Superusers and staff always have access
        if user.is_superuser or user.is_staff:
            return True
        # Check for tenant admin permission (admins have '*' which includes this)
        return user.has_tenant_perm('change_tenantgroup')


class TenantLogoView(APIView):
    """
    Upload or delete tenant logo.

    POST: Upload a new logo (multipart/form-data with 'logo' file field)
    DELETE: Remove the current logo
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    # Allowed image types for logo upload
    # No SVG: logos are served inline from a public prefix, and an SVG can carry script.
    ALLOWED_LOGO_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}
    ALLOWED_LOGO_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
    MAX_LOGO_SIZE = 5 * 1024 * 1024  # 5MB

    def _is_tenant_admin(self, user):
        if user.is_superuser or user.is_staff:
            return True
        return user.has_tenant_perm('change_tenantgroup')

    @extend_schema(
        request={'multipart/form-data': {'type': 'object', 'properties': {'logo': {'type': 'string', 'format': 'binary'}}}},
        responses={200: inline_serializer(
            name='TenantLogoResponse',
            fields={'logo_url': serializers.CharField(allow_null=True)}
        )}
    )
    def post(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise TenantContextRequired()

        if not self._is_tenant_admin(request.user):
            raise PermissionDenied("Only tenant administrators can upload logos.")

        logo = request.FILES.get('logo')
        if not logo:
            raise ValidationError({'logo': 'No logo file provided.'})

        # Validate file size
        if logo.size > self.MAX_LOGO_SIZE:
            raise ValidationError({'logo': f'Logo file too large. Maximum size is {self.MAX_LOGO_SIZE // (1024 * 1024)}MB.'})

        # Validate file extension
        import os
        ext = os.path.splitext(logo.name)[1].lower()
        if ext not in self.ALLOWED_LOGO_EXTENSIONS:
            raise ValidationError({
                'logo': f'Invalid file type. Allowed types: {", ".join(self.ALLOWED_LOGO_EXTENSIONS)}'
            })

        # Validate content type
        if logo.content_type not in self.ALLOWED_LOGO_TYPES:
            raise ValidationError({
                'logo': f'Invalid content type. Allowed types: {", ".join(self.ALLOWED_LOGO_TYPES)}'
            })

        # Delete old logo if exists
        if tenant.logo:
            tenant.logo.delete(save=False)

        tenant.logo = logo
        tenant.save()

        return Response({
            'logo_url': request.build_absolute_uri(tenant.logo.url)
        })

    @extend_schema(
        responses={200: inline_serializer(
            name='TenantLogoDeleteResponse',
            fields={'logo_url': serializers.CharField(allow_null=True)}
        )}
    )
    def delete(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise TenantContextRequired()

        if not self._is_tenant_admin(request.user):
            raise PermissionDenied("Only tenant administrators can delete logos.")

        if tenant.logo:
            tenant.logo.delete(save=True)

        return Response({'logo_url': None})


# =============================================================================
# TENANT CRUD (Platform Admin)
# =============================================================================

# Tenant.contact_email and .website are blank=True, so '' is a valid stored
# value -- and is what every tenant currently holds. `format: email` / `format:
# uri` cannot express "an email OR empty", so the generated client emitted
# .email() / .url() and rejected the entire Tenants list response.
#
# The data is not the problem: Django's own guidance is to use '' rather than
# NULL for blank string fields, so a null=True migration would be fighting the
# convention to paper over a schema that is simply less expressive than the
# field. `anyOf` states the real contract instead.
#
# Note the format comes from the field's VALIDATORS (EmailValidator /
# URLValidator), not the field class -- drf-spectacular merges it back in after
# any override that has a top-level `type`. An anyOf has no top-level type for
# it to attach to, which is why this form survives where a plain
# {'type': 'string'} override did not.
#
# Server-side write validation is untouched: these are still EmailField and
# URLField, so a malformed value is still rejected on the way in.
@extend_schema_field({'anyOf': [{'type': 'string', 'format': 'email'}, {'type': 'string', 'enum': ['']}], 'maxLength': 254})
class BlankableEmailField(serializers.EmailField):
    """EmailField whose schema says "an email, or blank" rather than "an email"."""


@extend_schema_field({'anyOf': [{'type': 'string', 'format': 'uri'}, {'type': 'string', 'enum': ['']}], 'maxLength': 200})
class BlankableURLField(serializers.URLField):
    """URLField whose schema says "a URL, or blank" rather than "a URL"."""


class TenantSerializer(serializers.ModelSerializer):
    """Serializer for Tenant model."""
    user_count = serializers.SerializerMethodField()
    logo_url = serializers.SerializerMethodField()
    contact_email = BlankableEmailField(required=False, allow_blank=True)
    website = BlankableURLField(required=False, allow_blank=True)

    class Meta:
        from Tracker.models import Tenant
        model = Tenant
        fields = [
            'id', 'name', 'slug', 'tier', 'status', 'is_active', 'is_demo',
            'trial_ends_at', 'created_at', 'updated_at', 'settings', 'user_count',
            'logo', 'logo_url', 'contact_email', 'contact_phone', 'website',
            'address', 'default_timezone',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'user_count', 'logo_url']

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_logo_url(self, obj):
        if obj.logo:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.logo.url)
            return obj.logo.url
        return None

    @extend_schema_field(serializers.IntegerField())
    def get_user_count(self, obj):
        # Its active members, wherever homed (the one membership rule).
        from Tracker.services.core.tenant_membership import active_member_q
        return User.objects.filter(active_member_q(obj), is_active=True).distinct().count()


class TenantCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating a new tenant with admin user."""
    admin_email = serializers.EmailField(write_only=True)
    admin_password = serializers.CharField(write_only=True, required=False)
    admin_first_name = serializers.CharField(write_only=True, default='Admin')
    admin_last_name = serializers.CharField(write_only=True, default='User')

    class Meta:
        from Tracker.models import Tenant
        model = Tenant
        fields = [
            'name', 'slug', 'tier', 'is_demo',
            'admin_email', 'admin_password', 'admin_first_name', 'admin_last_name'
        ]

    def validate_admin_email(self, value):
        # One account per email: a clash is a 400, not the unique constraint's 500.
        from Tracker.services.core.user import email_refusal
        refusal = email_refusal(value)
        if refusal:
            raise serializers.ValidationError(refusal)
        return value

    def validate_admin_password(self, value):
        # The same password rules as every other path (services/core/user).
        from Tracker.services.core.user import password_problems
        problems = password_problems(value) if value else []
        if problems:
            raise serializers.ValidationError(problems)
        return value

    def validate_slug(self, value):
        from Tracker.models import Tenant
        from Tracker.services.core.tenant_slug import validate_tenant_slug
        try:
            value = validate_tenant_slug(value)
        except ValueError as e:
            raise serializers.ValidationError(str(e))
        if Tenant.objects.filter(slug=value).exists():
            raise serializers.ValidationError("Tenant with this slug already exists.")
        return value

    @transaction.atomic
    def create(self, validated_data):
        from Tracker.models import Tenant

        # Extract admin user data
        admin_email = validated_data.pop('admin_email')
        admin_password = validated_data.pop('admin_password', None)
        admin_first_name = validated_data.pop('admin_first_name', 'Admin')
        admin_last_name = validated_data.pop('admin_last_name', 'User')

        # Create tenant
        tenant = Tenant.objects.create(
            status=Tenant.Status.ACTIVE,
            is_active=True,
            **validated_data
        )

        # Create admin user (is_staff=False — that flag is reserved for SaaS-vendor staff)
        user = User.objects.create_user(
            email=admin_email,
            username=admin_email,
            password=admin_password or get_random_string(length=16),
            first_name=admin_first_name,
            last_name=admin_last_name,
            tenant=tenant,
        )

        # Grant Tenant Admin role
        from Tracker.services.core.user import add_user_to_tenant_group, preset_group
        add_user_to_tenant_group(user, preset_group(tenant, 'tenant_admin'), tenant=tenant)

        return tenant


class TenantViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing tenants (platform admin only).

    Only available in SaaS mode and requires superuser/staff.
    """
    serializer_class = TenantSerializer
    permission_classes = [IsAdminUser]
    lookup_field = 'slug'

    # Regenerating the demo is the demo's Tenant Admin's too (every training track has the
    # trainer do it), so these two let any signed-in user in, and `_demo_regen_tenant`
    # decides. Everything else on tenants stays platform staff only.
    DEMO_REGEN_ACTIONS = ('regenerate_demo_data', 'regenerate_demo_status')

    def get_permissions(self):
        if self.action in self.DEMO_REGEN_ACTIONS:
            return [IsAuthenticated()]
        return super().get_permissions()

    def _demo_regen_tenant(self, request, slug):
        """The demo tenant, or the refusal: only slug 'demo', and only platform staff or an
        ACTIVE member of the demo tenant holding its admin permission (change_tenantgroup
        there) — by permission, never a group's name. The slug is checked before any
        lookup, so another tenant can't be acted on or probed through these actions."""
        from Tracker.services.core.demo_regenerate import DEMO_TENANT_SLUG
        if slug != DEMO_TENANT_SLUG:
            return None, Response(
                {"detail": f"Refused: regeneration only supported on slug='{DEMO_TENANT_SLUG}'."},
                status=status.HTTP_403_FORBIDDEN)
        tenant = self.get_object()
        user = request.user
        from Tracker.services.core.tenant_membership import user_is_tenant_member
        if not (user.is_staff or user.is_superuser) and not (
                user_is_tenant_member(user, tenant) and user.has_tenant_perm('change_tenantgroup', tenant)):
            return None, Response({"detail": "Only the demo's administrators can regenerate it."},
                                  status=status.HTTP_403_FORBIDDEN)
        return tenant, None

    def get_queryset(self):
        from Tracker.models import Tenant
        return Tenant.objects.all().order_by('-created_at')

    def get_serializer_class(self):
        if self.action == 'create':
            return TenantCreateSerializer
        return TenantSerializer

    @extend_schema(
        request=None,
        responses={200: inline_serializer(
            name='TenantSuspendResponse',
            fields={'status': serializers.CharField(), 'tenant': serializers.CharField()},
        )},
    )
    @action(detail=True, methods=['post'])
    def suspend(self, request, slug=None):
        """Suspend a tenant."""
        from Tracker.models import Tenant
        tenant = self.get_object()
        tenant.status = Tenant.Status.SUSPENDED
        tenant.status_changed_at = timezone.now()
        tenant.save(update_fields=['status', 'status_changed_at'])
        return Response({'status': 'suspended', 'tenant': tenant.slug})

    @extend_schema(
        request=None,
        responses={200: inline_serializer(
            name='TenantActivateResponse',
            fields={'status': serializers.CharField(), 'tenant': serializers.CharField()},
        )},
    )
    @action(detail=True, methods=['post'])
    def activate(self, request, slug=None):
        """Activate a suspended tenant."""
        from Tracker.models import Tenant
        tenant = self.get_object()
        tenant.status = Tenant.Status.ACTIVE
        tenant.status_changed_at = timezone.now()
        tenant.save(update_fields=['status', 'status_changed_at'])
        return Response({'status': 'active', 'tenant': tenant.slug})

    @action(detail=True, methods=['get'])
    def users(self, request, slug=None):
        """List users in a tenant."""
        tenant = self.get_object()
        # Its members, wherever homed (the one membership rule).
        from Tracker.services.core.tenant_membership import tenant_user_q
        users = User.objects.filter(tenant_user_q(tenant)).distinct().values(
            'id', 'email', 'first_name', 'last_name', 'is_active', 'is_staff', 'date_joined'
        )
        return Response(list(users))

    @extend_schema(
        request=None,
        responses={
            202: inline_serializer(
                name="RegenerateDemoQueued",
                fields={
                    "task_id": serializers.CharField(),
                    "status": serializers.CharField(),
                    "message": serializers.CharField(),
                },
            ),
            403: {"description": "Refused - slug is not 'demo'."},
        },
        description=(
            "Hard-destructive: wipe the demo tenant's data and reseed from the "
            "seed_demo command's preset state. Refuses on any tenant whose "
            "slug isn't 'demo' - defense in depth both here and in the "
            "service layer. Tenant admins only. Async via Celery; poll "
            "/regenerate-demo-status/{task_id}/ for completion."
        ),
        tags=["Tenants"],
    )
    @action(detail=True, methods=["post"], url_path="regenerate-demo-data")
    def regenerate_demo_data(self, request, slug=None):
        """Wipe + reseed the demo tenant. Refuses on any other tenant."""
        tenant, refusal = self._demo_regen_tenant(request, slug)
        if refusal is not None:
            return refusal
        user = request.user

        from uuid import uuid4
        from django.db import transaction
        from Tracker.tasks import regenerate_demo_data_task

        task_id = str(uuid4())
        from Tracker.services.core.task_owner import record_task_owner
        record_task_owner(task_id, tenant=tenant, user=user)
        transaction.on_commit(lambda: regenerate_demo_data_task.apply_async(
            kwargs={
                "tenant_id": str(tenant.id),
                "acting_user_id": user.id,
            },
            task_id=task_id,
        ))

        return Response(
            {
                "task_id": task_id,
                "status": "queued",
                "message": (
                    "Demo regeneration queued. Poll "
                    f"/api/Tenants/{tenant.slug}/regenerate-demo-status/{task_id}/ "
                    "for completion."
                ),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="task_id",
                location=OpenApiParameter.PATH,
                type=str,
                required=True,
                description="Celery task id from a queued regenerate-demo-data call",
            ),
        ],
        # Previously a description with no schema at all, which generated
        # `unknown` — the client could say nothing about the payload.
        responses={200: inline_serializer(
            name="RegenerateDemoStatusResponse",
            fields={
                "task_id": serializers.CharField(),
                "status": serializers.CharField(
                    help_text="Celery state: PENDING / PROGRESS / SUCCESS / FAILURE."),
                "progress": serializers.DictField(required=False),
                "result": serializers.DictField(required=False),
                "error": serializers.CharField(required=False),
            },
        )},
        tags=["Tenants"],
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"regenerate-demo-status/(?P<task_id>[^/.]+)",
    )
    def regenerate_demo_status(self, request, slug=None, task_id=None):
        """Poll the status of a queued demo-regeneration job."""
        from celery.result import AsyncResult
        tenant, refusal = self._demo_regen_tenant(request, slug)
        if refusal is not None:
            return refusal
        from Tracker.services.core.task_owner import is_task_owner
        if not is_task_owner(task_id, tenant=tenant, user=request.user):
            return Response({"detail": "Job not found."}, status=status.HTTP_404_NOT_FOUND)

        result = AsyncResult(task_id)
        payload = {"task_id": task_id, "status": result.status}
        if result.status == "SUCCESS":
            payload["result"] = result.result
        elif result.status == "FAILURE":
            payload["error"] = str(result.result) if result.result else "Unknown error"
        elif result.status == "PROGRESS":
            payload["progress"] = result.info or {}
        elif result.status == "PENDING":
            payload["progress"] = {"current": 0, "total": 0, "percent": 0}
        return Response(payload)


# =============================================================================
# SELF-SERVICE SIGNUP (SaaS)
# =============================================================================

class SignupSerializer(serializers.Serializer):
    """Serializer for self-service tenant signup."""
    # Tenant info
    company_name = serializers.CharField(max_length=100)
    slug = serializers.SlugField(required=False, help_text="Auto-generated from company name if not provided")

    # Admin user info
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, min_length=8)
    first_name = serializers.CharField(max_length=30)
    last_name = serializers.CharField(max_length=30)

    def validate_slug(self, value):
        from Tracker.models import Tenant
        from Tracker.services.core.tenant_slug import self_service_slug_refusal, validate_tenant_slug
        if not value:
            return value  # auto-generated from company_name in create()
        try:
            value = validate_tenant_slug(value)
        except ValueError as e:
            raise serializers.ValidationError(str(e))
        if self_service_slug_refusal(value):
            raise serializers.ValidationError(self_service_slug_refusal(value))
        if Tenant.objects.filter(slug=value).exists():
            raise serializers.ValidationError("This organization URL is already taken.")
        return value

    def validate_password(self, value):
        # The same password rules as every other path (services/core/user).
        from Tracker.services.core.user import password_problems
        problems = password_problems(value)
        if problems:
            raise serializers.ValidationError(problems)
        return value

    def validate_email(self, value):
        # One account per email (any case, as an email or a username): the shared rule.
        from Tracker.services.core.user import email_refusal
        refusal = email_refusal(value)
        if refusal:
            raise serializers.ValidationError(refusal)
        return value

    @transaction.atomic
    def create(self, validated_data):
        from Tracker.services.core.tenant_slug import create_self_service_tenant

        # A given slug was validated and checked free (validate_slug); else one is made.
        tenant = create_self_service_tenant(validated_data['company_name'],
                                            validated_data.get('slug'))

        # Create admin user (is_staff=False — that flag is reserved for SaaS-vendor staff)
        user = User.objects.create_user(
            email=validated_data['email'],
            username=validated_data['email'],
            password=validated_data['password'],
            first_name=validated_data['first_name'],
            last_name=validated_data['last_name'],
            tenant=tenant,
        )

        # Grant Tenant Admin role
        from Tracker.services.core.user import add_user_to_tenant_group, preset_group
        add_user_to_tenant_group(user, preset_group(tenant, 'tenant_admin'), tenant=tenant)

        return {
            'tenant': tenant,
            'user': user,
        }


class SignupView(APIView):
    """
    Self-service tenant signup endpoint.

    Creates a new tenant and admin user. Only available in SaaS mode.
    """
    permission_classes = [AllowAny]
    # Rate-limit this unauthenticated, side-effectful endpoint (mass tenant/user
    # creation + email enumeration). Keyed by client IP.
    throttle_classes = [ClientIPScopedRateThrottle]
    throttle_scope = 'signup'

    @extend_schema(
        request=SignupSerializer,
        responses={201: inline_serializer(
            name='SignupResponse',
            fields={
                'message': serializers.CharField(),
                'tenant': serializers.DictField(),
                'user': serializers.DictField(),
            }
        )}
    )
    def post(self, request):
        # Check if signup is enabled
        if not getattr(django_settings, 'SAAS_MODE', False):
            raise PermissionDenied("Self-service signup is not available in this deployment mode.")

        serializer = SignupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = serializer.save()

        tenant = result['tenant']
        user = result['user']

        return Response({
            'message': 'Account created successfully',
            'tenant': {
                'id': str(tenant.id),
                'name': tenant.name,
                'slug': tenant.slug,
            },
            'user': {
                'id': str(user.id),
                'email': user.email,
            }
        }, status=status.HTTP_201_CREATED)


# =============================================================================
# TENANT GROUP MANAGEMENT (Tenant Admin Self-Service)
# =============================================================================

class TenantGroupSerializer(serializers.ModelSerializer):
    """Serializer for TenantGroup with permission counts."""
    permission_count = serializers.SerializerMethodField()
    member_count = serializers.SerializerMethodField()
    preset_key = serializers.SerializerMethodField()

    class Meta:
        from Tracker.models import TenantGroup
        model = TenantGroup
        fields = [
            'id', 'name', 'description', 'is_custom',
            'permission_count', 'member_count', 'preset_key',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'is_custom']

    @extend_schema_field(serializers.IntegerField())
    def get_permission_count(self, obj) -> int:
        return obj.permissions.count()

    @extend_schema_field(serializers.IntegerField())
    def get_member_count(self, obj) -> int:
        return obj.role_assignments.count()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_preset_key(self, obj) -> str | None:
        """The preset the group was made from (its stored key — never its name)."""
        return obj.preset_key or None


class TenantGroupDetailSerializer(TenantGroupSerializer):
    """Detailed serializer including permissions list."""
    permissions = serializers.SerializerMethodField()

    class Meta(TenantGroupSerializer.Meta):
        fields = TenantGroupSerializer.Meta.fields + ['permissions']

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_permissions(self, obj) -> list[str]:
        return list(obj.permissions.values_list('codename', flat=True))


class UserRoleSerializer(SecureModelMixin):
    """Serializer for UserRole (group membership)."""
    user_email = serializers.CharField(source='user.email', read_only=True)
    user_name = serializers.SerializerMethodField()
    group_name = serializers.CharField(source='group.name', read_only=True)
    facility_name = serializers.CharField(source='facility.name', read_only=True, allow_null=True)
    company_name = serializers.CharField(source='company.name', read_only=True, allow_null=True)
    granted_by_name = serializers.SerializerMethodField()

    class Meta:
        from Tracker.models import UserRole
        model = UserRole
        fields = [
            'id', 'user', 'user_email', 'user_name',
            'group', 'group_name',
            'facility', 'facility_name',
            'company', 'company_name',
            'granted_at', 'granted_by', 'granted_by_name'
        ]
        read_only_fields = ['id', 'granted_at', 'granted_by', 'granted_by_name']

    @extend_schema_field(serializers.CharField())
    def get_user_name(self, obj) -> str:
        return obj.user.get_full_name() or obj.user.email

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_granted_by_name(self, obj) -> str | None:
        if obj.granted_by:
            return obj.granted_by.get_full_name() or obj.granted_by.email
        return None


class TenantGroupViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing tenant groups (TenantGroup).

    Allows tenant admins to:
    - List/create/update/delete groups
    - Manage permissions on groups
    - Manage group membership (UserRoles)
    - Clone groups and create from presets
    """
    serializer_class = TenantGroupSerializer
    permission_classes = [IsAuthenticated, TenantAccessPermission]
    lookup_field = 'id'

    def get_queryset(self):
        from Tracker.models import TenantGroup
        if getattr(self, 'swagger_fake_view', False):
            return TenantGroup.objects.none()

        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return TenantGroup.objects.none()
        # Reading the roles and their permissions is view_tenantgroup's (every staff
        # role holds it; a portal customer doesn't).
        user = self.request.user
        if not (user.is_superuser or user.is_staff or user.has_tenant_perm('view_tenantgroup')):
            raise PermissionDenied("You don't have permission to view roles.")

        return TenantGroup.objects.filter(tenant=tenant).prefetch_related(
            'permissions', 'role_assignments__user'
        ).order_by('name')

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return TenantGroupDetailSerializer
        return TenantGroupSerializer

    def check_admin_permission(self, request):
        """Check if user can manage groups."""
        if request.user.is_superuser or request.user.is_staff:
            return True
        return request.user.has_tenant_perm('change_tenantgroup')

    @staticmethod
    def _refuse_taken_name(tenant, name, exclude=None):
        """A 400 naming the clash, never the unique constraint's 500."""
        from Tracker.models import TenantGroup
        taken = TenantGroup.objects.filter(tenant=tenant, name__iexact=(name or '').strip())
        if exclude is not None:
            taken = taken.exclude(pk=exclude.pk)
        if taken.exists():
            raise ValidationError({'name': 'A group with this name already exists.'})

    def create(self, request, *args, **kwargs):
        if not self.check_admin_permission(request):
            raise PermissionDenied("Only administrators can create groups.")

        from Tracker.models import TenantGroup
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise TenantContextRequired()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self._refuse_taken_name(tenant, serializer.validated_data['name'])

        group = TenantGroup.objects.create(
            tenant=tenant,
            name=serializer.validated_data['name'],
            description=serializer.validated_data.get('description', ''),
            is_custom=True
        )

        return Response(TenantGroupSerializer(group).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        if not self.check_admin_permission(request):
            raise PermissionDenied("Only administrators can update groups.")
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        # A rename moves the approval templates that auto-assign the group by name with
        # it, in one transaction (services/core/group_rename.py).
        from django.db import transaction
        from Tracker.services.core.group_rename import rename_group
        new_name = serializer.validated_data.pop('name', None)
        if new_name is not None and new_name != serializer.instance.name:
            self._refuse_taken_name(serializer.instance.tenant, new_name, exclude=serializer.instance)
        with transaction.atomic():
            group = serializer.save()
            if new_name is not None:
                rename_group(group, new_name)

    def destroy(self, request, *args, **kwargs):
        if not self.check_admin_permission(request):
            raise PermissionDenied("Only administrators can delete groups.")

        instance = self.get_object()
        if instance.role_assignments.exists():
            raise ValidationError({'detail': 'Cannot delete group with members. Remove all members first.'})

        return super().destroy(request, *args, **kwargs)

    # -------------------------------------------------------------------------
    # Permission Management
    # -------------------------------------------------------------------------

    # Per-method: this action's four methods return different shapes, and both
    # request and response are validated by the generated client at runtime.
    @extend_schema(
        methods=['GET'],
        request=None,
        # Raw array, not inline_serializer(many=True): the handler returns
        # Response(list(perms)) without paginating, so the many=True form would
        # declare this viewset's pagination wrapper and rename the operation.
        responses={200: {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'id': {'type': 'integer'},
                    'codename': {'type': 'string'},
                    'name': {'type': 'string'},
                    'content_type__app_label': {'type': 'string'},
                },
            },
        }},
    )
    @extend_schema(
        methods=['PUT', 'POST', 'DELETE'],
        request=inline_serializer(
            name='TenantGroupPermissionsRequest',
            fields={
                'permissions': serializers.ListField(child=serializers.CharField()),
            }
        ),
        responses={200: inline_serializer(
            name='TenantGroupPermissionsResponse',
            fields={
                'status': serializers.CharField(),
                'count': serializers.IntegerField(),
            }
        )}
    )
    @action(detail=True, methods=['get', 'put', 'post', 'delete'], url_path='permissions')
    def permissions(self, request, id=None):
        """
        Manage permissions on a group.

        GET: List current permissions
        PUT: Replace all permissions
        POST: Add permissions
        DELETE: Remove permissions
        """
        if not self.check_admin_permission(request):
            raise PermissionDenied("Only administrators can manage group permissions.")

        group = self.get_object()
        Permission = self._get_permission_model()

        if request.method == 'GET':
            perms = group.permissions.values('id', 'codename', 'name', 'content_type__app_label')
            return Response(list(perms))

        codenames = request.data.get('permissions', [])
        if not isinstance(codenames, list):
            raise ValidationError({'permissions': 'Must be a list of permission codenames.'})

        # Tenant-grantable only: a bare codename filter also matches Django's admin
        # permissions, which share four codenames with django-auditlog (see presets).
        from Tracker.presets import grantable_permissions
        from Tracker.services.core.tenant_membership import lockout_refusal, permission_grant_refusal
        perms = grantable_permissions(codenames)

        # Only permissions the actor holds go on or come off, and never so that no one
        # is left able to manage users.
        wanted = set(perms.values_list('codename', flat=True))
        current = set(group.permissions.values_list('codename', flat=True))
        added, removed = {
            'PUT': (wanted - current, current - wanted),
            'POST': (wanted - current, set()),
            'DELETE': (set(), wanted & current),
        }[request.method]
        refusal = permission_grant_refusal(request.user, added | removed, group.tenant)
        if refusal:
            raise PermissionDenied(refusal)
        lockout = removed and lockout_refusal(group.tenant,
                                              without_perms={(group.id, c) for c in removed})
        if lockout:
            raise ValidationError({'detail': lockout})

        if request.method == 'PUT':
            group.permissions.set(perms)
            return Response({'status': 'replaced', 'count': perms.count()})

        elif request.method == 'POST':
            group.permissions.add(*perms)
            return Response({'status': 'added', 'count': perms.count()})

        elif request.method == 'DELETE':
            group.permissions.remove(*perms)
            return Response({'status': 'removed', 'count': perms.count()})

    def _get_permission_model(self):
        from django.contrib.auth.models import Permission
        return Permission

    # -------------------------------------------------------------------------
    # Member Management
    # -------------------------------------------------------------------------

    @extend_schema(
        methods=['GET'],
        request=None,
        # $ref'd array rather than UserRoleSerializer(many=True): the handler
        # returns Response(serializer.data) without paginating, and many=True
        # would declare this viewset's pagination wrapper around it.
        responses={200: {
            'type': 'array',
            'items': {'$ref': '#/components/schemas/UserRole'},
        }}
    )
    @extend_schema(
        methods=['POST'],
        # Types match the pks the handler looks up with: User is a BigAutoField,
        # Facility and Companies are UUIDs. Declared as CharField these all
        # generated as strings, so callers holding a numeric user pk had to
        # String() it -- which DRF coerces back, making the contract a lie that
        # happened to work.
        request=inline_serializer(
            name='TenantGroupMemberRequest',
            fields={
                'user_id': serializers.IntegerField(),
                'facility_id': serializers.UUIDField(required=False, allow_null=True),
                'company_id': serializers.UUIDField(required=False, allow_null=True),
            }
        ),
        responses={201: UserRoleSerializer}
    )
    @action(detail=True, methods=['get', 'post'], url_path='members')
    def members(self, request, id=None):
        """
        Manage group members (UserRoles).

        GET: List members
        POST: Add member (user_id required, facility_id/company_id optional)
        """
        if not self.check_admin_permission(request):
            raise PermissionDenied("Only administrators can manage group members.")

        group = self.get_object()

        if request.method == 'GET':
            roles = group.role_assignments.select_related('user', 'facility', 'company', 'granted_by')
            serializer = UserRoleSerializer(roles, many=True)
            return Response(serializer.data)

        # POST - add member
        from Tracker.models import UserRole
        from Tracker.services.core.tenant_membership import group_grant_refusal
        refusal = group_grant_refusal(request.user, group)
        if refusal:
            raise PermissionDenied(refusal)
        user_id = request.data.get('user_id')
        if not user_id:
            raise ValidationError({'user_id': 'This field is required.'})

        # A member of this tenant, wherever they're homed.
        from django.core.exceptions import ValidationError as DjangoValidationError
        from Tracker.models import Companies, Facility
        from Tracker.services.core.tenant_membership import tenant_user_q
        try:
            user = User.objects.filter(tenant_user_q(request.tenant), id=int(user_id)).first()  # tenant-safe: membership filter
        except (TypeError, ValueError):
            user = None
        if user is None:
            raise ResourceNotFound("User not found in this tenant.")

        # A facility or company scoping the role must be this organisation's.
        scope = {}
        for field, model in (('facility_id', Facility), ('company_id', Companies)):
            value = request.data.get(field)
            if value in (None, ''):
                continue
            try:
                ok = model.objects.filter(pk=value, tenant=group.tenant).exists()  # tenant-safe: explicit tenant filter
            except (DjangoValidationError, ValueError):
                ok = False
            if not ok:
                raise ValidationError({field: 'Not one of this organisation\'s.'})
            scope[field] = value

        role, created = UserRole.objects.get_or_create(
            user=user,
            group=group,
            facility_id=scope.get('facility_id'),
            company_id=scope.get('company_id'),
            defaults={'granted_by': request.user}
        )

        if not created:
            raise ValidationError({'user_id': 'User is already a member of this group.'})

        return Response(UserRoleSerializer(role).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        parameters=[OpenApiParameter(name='user_id', location='path', type=int, description='User pk to remove')],
        responses={200: inline_serializer(name='RemoveMemberResponse', fields={'status': serializers.CharField()})}
    )
    # DELETE carries no body, so nothing falls back here -- request=None is
    # stated only so the "undeclared action" scan stays clean and a reader
    # doesn't have to re-derive that this one is safe.
    @extend_schema(request=None)
    @action(detail=True, methods=['delete'], url_path='members/(?P<user_id>[^/.]+)')
    def remove_member(self, request, id=None, user_id=None):
        """Remove a user from the group."""
        if not self.check_admin_permission(request):
            raise PermissionDenied("Only administrators can remove group members.")

        group = self.get_object()
        from Tracker.services.core.tenant_membership import (
            group_grant_refusal, lockout_refusal, member_change_refusal)
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            raise ResourceNotFound("User is not a member of this group.")
        target = User.objects.filter(pk=user_id).first()  # tenant-safe: only the role row in this tenant's group is touched
        refusal = group_grant_refusal(request.user, group) or (
            target is not None and member_change_refusal(request.user, target, group.tenant))
        if refusal:
            raise PermissionDenied(refusal)
        if target is not None:
            lockout = lockout_refusal(group.tenant, without_roles={(target.id, group.id)})
            if lockout:
                raise ValidationError({'detail': lockout})
        deleted, _ = group.role_assignments.filter(user_id=user_id).delete()

        if deleted == 0:
            raise ResourceNotFound("User is not a member of this group.")

        return Response({'status': 'removed'})

    # -------------------------------------------------------------------------
    # Clone & Preset Actions
    # -------------------------------------------------------------------------

    @extend_schema(
        request=inline_serializer(
            name='TenantGroupCloneRequest',
            fields={
                'name': serializers.CharField(),
                'description': serializers.CharField(required=False, allow_blank=True),
            }
        ),
        responses={201: TenantGroupDetailSerializer}
    )
    @action(detail=True, methods=['post'], url_path='clone')
    def clone(self, request, id=None):
        """Clone a group with a new name."""
        if not self.check_admin_permission(request):
            raise PermissionDenied("Only administrators can clone groups.")

        source = self.get_object()
        new_name = request.data.get('name')
        if not new_name:
            raise ValidationError({'name': 'This field is required.'})

        from Tracker.models import TenantGroup
        from Tracker.services.core.tenant_membership import permission_grant_refusal
        self._refuse_taken_name(source.tenant, new_name)
        refusal = permission_grant_refusal(
            request.user, set(source.permissions.values_list('codename', flat=True)), source.tenant)
        if refusal:
            raise PermissionDenied(refusal)

        new_group = TenantGroup.objects.create(
            tenant=source.tenant,
            name=new_name,
            description=request.data.get('description', source.description),
            is_custom=True
        )
        new_group.permissions.set(source.permissions.all())

        return Response(TenantGroupDetailSerializer(new_group).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'], url_path='preset-diff')
    def preset_diff(self, request, id=None):
        """
        Compare group permissions against its original preset.

        Returns added/removed permissions vs the preset template.
        """
        group = self.get_object()

        # The preset it was made from (its key — a renamed preset group keeps it).
        from Tracker.presets import GROUP_PRESETS
        preset_key = group.preset_key if group.preset_key in GROUP_PRESETS else None

        if not preset_key:
            return Response({
                'preset': None,
                'message': 'No matching preset found (custom group)'
            })

        preset = GROUP_PRESETS[preset_key]
        if preset['permissions'] == '__all__':
            preset_perms = set(self._get_permission_model().objects.values_list('codename', flat=True))
        else:
            preset_perms = set(preset['permissions'])

        current_perms = set(group.permissions.values_list('codename', flat=True))

        return Response({
            'preset': preset_key,
            'preset_name': preset['name'],
            'added': sorted(current_perms - preset_perms),
            'removed': sorted(preset_perms - current_perms),
            'unchanged_count': len(current_perms & preset_perms)
        })

    @extend_schema(
        request=inline_serializer(
            name='TenantGroupFromPresetRequest',
            fields={
                'preset': serializers.CharField(),
                'name': serializers.CharField(required=False),
            },
        ),
        responses={201: TenantGroupDetailSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=False, methods=['post'], url_path='from-preset')
    def from_preset(self, request):
        """Create a new group from a preset template."""
        if not self.check_admin_permission(request):
            raise PermissionDenied("Only administrators can create groups from presets.")

        preset_key = request.data.get('preset')
        custom_name = request.data.get('name')  # Optional override

        from Tracker.groups import GroupSeeder
        from Tracker.presets import GROUP_PRESETS
        # Tenant presets only: the platform's own (system_admin) isn't one.
        if preset_key not in GROUP_PRESETS or preset_key in GroupSeeder.SKIP_FOR_TENANT_SEEDING:
            raise ValidationError({
                'preset': f"Unknown preset: '{preset_key}'.",
                'available': list(GROUP_PRESETS.keys())
            })

        preset = GROUP_PRESETS[preset_key]
        name = custom_name or preset['name']

        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise TenantContextRequired()

        from Tracker.models import TenantGroup
        from Tracker.presets import grantable_permissions
        from Tracker.services.core.tenant_membership import permission_grant_refusal
        self._refuse_taken_name(tenant, name)
        # Tenant-grantable permissions only (no Django admin ones), and only ones the
        # actor holds.
        perms = grantable_permissions(None if preset['permissions'] == '__all__'
                                      else preset['permissions'])
        refusal = permission_grant_refusal(
            request.user, set(perms.values_list('codename', flat=True)), tenant)
        if refusal:
            raise PermissionDenied(refusal)

        group = TenantGroup.objects.create(
            tenant=tenant,
            name=name,
            description=preset['description'],
            # Made from a preset, whatever it's called: it carries the key and takes the
            # preset's updates (sync_permissions), as preset_diff reads it.
            is_custom=False,
            preset_key=preset_key,
        )
        group.permissions.set(perms)

        return Response(TenantGroupDetailSerializer(group).data, status=status.HTTP_201_CREATED)


# =============================================================================
# PERMISSION LIST (For UI Dropdowns)
# =============================================================================

class PermissionListView(APIView):
    """
    List all available permissions, optionally grouped by category.

    Used by frontend permission picker UI.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(name='grouped', type=bool, description='Group by category')
        ],
        responses={200: inline_serializer(
            name='PermissionListResponse',
            fields={
                'permissions': serializers.ListField(child=serializers.DictField()),
            }
        )}
    )
    def get(self, request):
        from django.contrib.auth.models import Permission

        grouped = request.query_params.get('grouped', 'false').lower() == 'true'

        perms = Permission.objects.select_related('content_type').order_by(
            'content_type__app_label', 'codename'
        )

        if not grouped:
            return Response({
                'permissions': list(perms.values('id', 'codename', 'name'))
            })

        # Group by category (content_type app_label + model)
        categories = {}
        for perm in perms:
            # Create category key from model name
            model = perm.content_type.model
            category = self._categorize_permission(model, perm.codename)

            if category not in categories:
                categories[category] = []

            categories[category].append({
                'id': perm.id,
                'codename': perm.codename,
                'name': perm.name,
                'model': model
            })

        return Response({'categories': categories})

    def _categorize_permission(self, model, codename):
        """Map models to user-friendly categories."""
        category_map = {
            # Core
            'user': 'Users & Access',
            'userinvitation': 'Users & Access',
            'tenantgroup': 'Users & Access',
            'userrole': 'Users & Access',
            'facility': 'Organization',
            'companies': 'Organization',
            # Production
            'orders': 'Production',
            'parts': 'Production',
            'workorder': 'Production',
            'parttypes': 'Production',
            # Process
            'processes': 'Process Management',
            'steps': 'Process Management',
            'processstep': 'Process Management',
            'stepedge': 'Process Management',
            'stepexecution': 'Process Management',
            # Quality
            'qualityreports': 'Quality',
            'qualityerrorslist': 'Quality',
            'quarantinedisposition': 'Quality',
            'capa': 'CAPA',
            'capatasks': 'CAPA',
            'rcarecord': 'CAPA',
            # Documents
            'documents': 'Documents',
            'documenttype': 'Documents',
            'threedmodel': 'Documents',
            # Equipment
            'equipments': 'Equipment',
            'equipmenttype': 'Equipment',
            'calibrationrecord': 'Equipment',
            # Sampling
            'samplingrule': 'Sampling',
            'samplingruleset': 'Sampling',
            # Approvals
            'approvaltemplate': 'Approvals',
            'approvalrequest': 'Approvals',
            'approvalresponse': 'Approvals',
            # Training
            'trainingrecord': 'Training',
            'trainingtype': 'Training',
            # SPC
            'measurementresult': 'SPC & Measurements',
            'measurementdefinition': 'SPC & Measurements',
            'spcbaseline': 'SPC & Measurements',
        }

        return category_map.get(model, 'Other')


# =============================================================================
# PRESET LIST
# =============================================================================

class PresetListView(APIView):
    """List available group presets."""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: inline_serializer(
            name='PresetListResponse',
            fields={
                'presets': serializers.ListField(child=serializers.DictField())
            }
        )}
    )
    def get(self, request):
        from Tracker.groups import GroupSeeder
        from Tracker.presets import GROUP_PRESETS

        presets = [
            {
                'key': key,
                'name': preset['name'],
                'description': preset['description'],
                'permission_count': 'all' if preset['permissions'] == '__all__' else len(preset['permissions'])
            }
            for key, preset in GROUP_PRESETS.items()
            # Tenant presets only: the platform's own (system_admin) can't be made here.
            if key not in GroupSeeder.SKIP_FOR_TENANT_SEEDING
        ]

        return Response({'presets': presets})


# =============================================================================
# EFFECTIVE PERMISSIONS (For a User)
# =============================================================================

class EffectivePermissionsView(APIView):
    """
    Get effective permissions for a user (union of all their groups).

    Admins can check any user; regular users can only check themselves.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: inline_serializer(
            name='EffectivePermissionsResponse',
            fields={
                'user_id': serializers.CharField(),
                'user_email': serializers.CharField(),
                'groups': serializers.ListField(child=serializers.DictField()),
                'effective_permissions': serializers.ListField(child=serializers.CharField()),
                'total_count': serializers.IntegerField()
            }
        )}
    )
    def get(self, request, user_id=None):
        target_user_id = user_id or request.user.id

        # Check permission to view other users
        if str(target_user_id) != str(request.user.id):
            if not (request.user.is_superuser or request.user.is_staff or
                    request.user.has_tenant_perm('view_user')):
                raise PermissionDenied("You can only view your own permissions.")

        try:
            target_user = User.objects.get(id=int(target_user_id))  # user-lookup-ok: checked against the request tenant below
        except (User.DoesNotExist, TypeError, ValueError):
            raise ResourceNotFound("User not found.")

        # Get all permissions from all groups
        # The request's organisation — never the person's home one by default. Your own,
        # with none named, are judged where the middleware would land you (an ACTIVE
        # membership, home first while it's one).
        tenant = getattr(request, 'tenant', None)
        if tenant is None and target_user.pk == request.user.pk:
            from Tracker.middleware import TenantMiddleware
            tenant = TenantMiddleware(lambda r: None)._fallback_tenant(request.user)
        if tenant is None:
            raise ValidationError({'detail': 'No organisation selected.'})
        # Someone else's: only a user of the request tenant — another tenant's account,
        # its email and roles, was readable by id (security hotfix 12/17).
        if target_user.pk != request.user.pk and not request.user.is_superuser:
            from Tracker.services.core.tenant_membership import is_tenant_user
            if not is_tenant_user(target_user, getattr(request, 'tenant', None)):
                raise ResourceNotFound("User not found.")

        from Tracker.models import UserRole
        roles = UserRole.objects.filter(
            user=target_user,
            group__tenant=tenant
        ).select_related('group', 'facility', 'company')

        # Collect permissions
        all_perms = set()
        groups_info = []

        for role in roles:
            perms = set(role.group.permissions.values_list('codename', flat=True))
            all_perms.update(perms)
            groups_info.append({
                'group_id': str(role.group.id),
                'group_name': role.group.name,
                'facility': role.facility.name if role.facility else None,
                'company': role.company.name if role.company else None,
                'permission_count': len(perms)
            })

        return Response({
            'user_id': str(target_user.id),
            'user_email': target_user.email,
            'groups': groups_info,
            'effective_permissions': sorted(all_perms),
            'total_count': len(all_perms)
        })


# =============================================================================
# USER TENANTS (Multi-tenant switching)
# =============================================================================

class UserTenantsView(APIView):
    """
    List all tenants the current user has access to.
    Used for the tenant switcher in the sidebar.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: inline_serializer(
            name='UserTenantsResponse',
            many=True,
            fields={
                'id': serializers.UUIDField(),
                'name': serializers.CharField(),
                'slug': serializers.CharField(),
                'logo_url': serializers.CharField(allow_null=True),
                'tier': serializers.CharField(),
                'is_current': serializers.BooleanField(),
            }
        )}
    )
    def get(self, request):
        from Tracker.models import Tenant

        user = request.user
        current_tenant = getattr(request, 'tenant', None)

        # Staff/superusers can see and switch to all tenants (for support)
        if user.is_staff or user.is_superuser:
            tenants = list(Tenant.objects.filter(is_active=True).order_by('name'))
        else:
            # The tenants this user may enter: home and role tenants as the membership
            # rule reads them (tenant_membership.user_is_tenant_member — active, a
            # suspended one left out, legacy access healed forward).
            from Tracker.models import TenantMembership, UserRole
            from Tracker.services.core.tenant_membership import user_is_tenant_member
            candidates = set()
            if user.tenant:
                candidates.add(user.tenant)
            # tenant-safe: intentionally cross-tenant — enumerates every tenant this user belongs to
            for role in UserRole.objects.filter(user=user).select_related('group__tenant'):
                if role.group and role.group.tenant:
                    candidates.add(role.group.tenant)
            # tenant-safe: the user's own memberships
            candidates |= {m.tenant for m in TenantMembership.objects.filter(user=user).select_related('tenant')}
            tenants = sorted((t for t in candidates if t.is_active and user_is_tenant_member(user, t)),
                             key=lambda t: t.name)

        # Build response
        result = []
        for tenant in tenants:
            logo_url = None
            if tenant.logo:
                logo_url = request.build_absolute_uri(tenant.logo.url)

            result.append({
                'id': str(tenant.id),
                'name': tenant.name,
                'slug': tenant.slug,
                'logo_url': logo_url,
                'tier': tenant.tier,
                'is_current': current_tenant and str(tenant.id) == str(current_tenant.id),
            })

        return Response(result)


class DemoResetView(APIView):
    """
    Reset demo tenant data to a fresh state.

    Only available for demo tenants and requires admin permissions.
    Calls the reset_demo management command which clears and repopulates data.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,
        responses={
            200: inline_serializer(
                name='DemoResetResponse',
                fields={
                    'success': serializers.BooleanField(),
                    'message': serializers.CharField(),
                    'reset_at': serializers.DateTimeField(),
                }
            ),
            403: inline_serializer(
                name='DemoResetForbidden',
                fields={'detail': serializers.CharField()}
            ),
        }
    )
    def post(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise TenantContextRequired()

        # Only allow on demo tenants
        if not tenant.is_demo:
            raise PermissionDenied("Demo reset is only available for demo tenants.")

        # Require admin permission
        user = request.user
        if not (user.is_superuser or user.is_staff or user.has_tenant_perm('change_tenantgroup')):
            raise PermissionDenied("Only administrators can reset demo data.")

        # The one reset path: reset_demo → regenerate_demo_data (this tenant only).
        from django.core.management import call_command
        from io import StringIO

        out = StringIO()
        try:
            call_command('reset_demo', slug=tenant.slug, yes=True, stdout=out)
        except Exception as e:
            return Response(
                {'detail': f'Reset failed: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # Refresh tenant to get updated timestamp
        tenant.refresh_from_db()
        reset_at = tenant.settings.get('last_reset_at', timezone.now().isoformat())

        return Response({
            'success': True,
            'message': 'Demo data has been reset successfully',
            'reset_at': reset_at,
        })


class SwitchTenantView(APIView):
    """
    Switch the current user's active tenant context.
    Stores the selected tenant in the session.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=inline_serializer(
            name='SwitchTenantRequest',
            fields={
                'tenant_id': serializers.UUIDField(),
            }
        ),
        responses={200: inline_serializer(
            name='SwitchTenantResponse',
            fields={
                'success': serializers.BooleanField(),
                'tenant_id': serializers.UUIDField(),
                'tenant_name': serializers.CharField(),
            }
        )}
    )
    def post(self, request):
        from Tracker.models import Tenant, UserRole

        tenant_id = request.data.get('tenant_id')
        if not tenant_id:
            raise ValidationError({'tenant_id': 'This field is required.'})

        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            tenant = Tenant.objects.get(id=tenant_id)
        except (Tenant.DoesNotExist, DjangoValidationError, ValueError):
            raise ResourceNotFound("Tenant not found.")

        # The one membership rule: an ACTIVE membership (superusers / vendor staff pass);
        # a suspended member can't switch back in.
        from Tracker.services.core.tenant_membership import user_is_tenant_member
        if not user_is_tenant_member(request.user, tenant):
            raise TenantAccessDenied("You do not have access to this organization.")

        # Store in session
        request.session['active_tenant_id'] = str(tenant.id)
        request.session.modified = True

        return Response({
            'success': True,
            'tenant_id': str(tenant.id),
            'tenant_name': tenant.name,
        })


# =============================================================================
# TENANT LLM PROVIDER (Per-tenant AI configuration)
# =============================================================================

class TenantLLMProviderSerializer(serializers.ModelSerializer):
    """
    Serializer for TenantLLMProvider.

    API keys are write-only for security - they are never returned in responses.
    Instead, we return has_api_key to indicate if a key is configured.
    """
    # Write-only: accept API key on create/update but never return it
    api_key = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        help_text="API key (write-only, never returned in responses)"
    )

    # Read-only: indicate if API key is set without exposing it
    has_api_key = serializers.SerializerMethodField()

    # Read-only: full model name for display
    full_model_name = serializers.CharField(read_only=True)

    # Read-only: provider display name
    provider_display = serializers.CharField(source='get_provider_display', read_only=True)

    class Meta:
        from Tracker.models import TenantLLMProvider
        model = TenantLLMProvider
        fields = [
            'id', 'provider', 'provider_display', 'is_default', 'is_enabled',
            'model_name', 'full_model_name', 'base_url',
            'api_key', 'has_api_key',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_has_api_key(self, obj) -> bool:
        return obj.has_api_key

    def validate(self, attrs):
        """Validate provider-specific requirements."""
        provider = attrs.get('provider', getattr(self.instance, 'provider', None))
        api_key = attrs.get('api_key', '')
        base_url = attrs.get('base_url', '')

        # OpenAI and Anthropic require API keys (unless updating other fields)
        if provider in ('openai', 'anthropic'):
            # Only require API key on create, or if explicitly clearing it
            if not self.instance and not api_key:
                raise ValidationError({
                    'api_key': f'API key is required for {provider}.'
                })

        # Ollama requires base_url
        if provider == 'ollama':
            if not self.instance and not base_url:
                # Default to localhost if not provided
                attrs['base_url'] = 'http://localhost:11434'

        return attrs


class TenantLLMProviderViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing tenant LLM provider configurations.

    Only accessible by tenant admins.

    Endpoints:
    - GET /api/tenant/llm-providers/ - List all providers for current tenant
    - POST /api/tenant/llm-providers/ - Create a new provider config
    - GET /api/tenant/llm-providers/{id}/ - Get provider details
    - PATCH /api/tenant/llm-providers/{id}/ - Update provider config
    - DELETE /api/tenant/llm-providers/{id}/ - Delete provider config
    - POST /api/tenant/llm-providers/{id}/set-default/ - Set as default provider
    """
    serializer_class = TenantLLMProviderSerializer
    permission_classes = [IsAuthenticated, TenantAccessPermission]
    lookup_field = 'id'

    def get_queryset(self):
        from Tracker.models import TenantLLMProvider

        if getattr(self, 'swagger_fake_view', False):
            return TenantLLMProvider.objects.none()

        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return TenantLLMProvider.objects.none()

        return TenantLLMProvider.objects.filter(tenant=tenant)

    def _is_tenant_admin(self, user):
        """Check if user is a tenant admin."""
        if user.is_superuser or user.is_staff:
            return True
        return user.has_tenant_perm('change_tenantgroup')

    def _check_admin(self, request):
        """Raise PermissionDenied if user is not a tenant admin."""
        if not self._is_tenant_admin(request.user):
            raise PermissionDenied("Only tenant administrators can manage LLM providers.")

    def list(self, request, *args, **kwargs):
        self._check_admin(request)
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        self._check_admin(request)
        return super().retrieve(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        self._check_admin(request)

        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise TenantContextRequired()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Check if provider already exists for this tenant
        from Tracker.models import TenantLLMProvider
        provider = serializer.validated_data.get('provider')
        if TenantLLMProvider.objects.filter(tenant=tenant, provider=provider).exists():
            raise ValidationError({
                'provider': f'A configuration for {provider} already exists. Update it instead.'
            })

        # Create with tenant set
        instance = serializer.save(tenant=tenant)

        return Response(
            TenantLLMProviderSerializer(instance).data,
            status=status.HTTP_201_CREATED
        )

    def update(self, request, *args, **kwargs):
        self._check_admin(request)

        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)

        # Don't clear API key if not provided in partial update
        if partial and 'api_key' not in request.data:
            serializer.validated_data.pop('api_key', None)

        serializer.save()

        return Response(serializer.data)

    def destroy(self, request, *args, **kwargs):
        self._check_admin(request)

        instance = self.get_object()

        # Warn if deleting the default provider
        if instance.is_default:
            # Find another provider to make default, or just delete
            from Tracker.models import TenantLLMProvider
            other = TenantLLMProvider.objects.filter(
                tenant=instance.tenant,
                is_enabled=True
            ).exclude(pk=instance.pk).first()

            if other:
                other.is_default = True
                other.save()

        instance.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=None,
        responses={200: inline_serializer(
            name='TenantLLMProviderSetDefaultResponse',
            fields={
                'success': serializers.BooleanField(),
                'message': serializers.CharField(),
            },
        )},
    )
    @action(detail=True, methods=['post'], url_path='set-default')
    def set_default(self, request, id=None):
        """Set this provider as the default for the tenant."""
        self._check_admin(request)

        instance = self.get_object()

        if not instance.is_enabled:
            raise ValidationError({'detail': 'Cannot set a disabled provider as default.'})

        instance.is_default = True
        instance.save()  # save() handles clearing other defaults

        return Response({
            'success': True,
            'message': f'{instance.get_provider_display()} is now the default provider.'
        })

    # Two arms, discriminated by `configured` -- the unconfigured one carries a
    # message and nothing else. Undeclared, spectacular inferred the full
    # TenantLLMProvider model serializer, so the client rejected both.
    @extend_schema(responses={200: inline_serializer(
        name='TenantLLMProviderDefault',
        fields={
            'configured': serializers.BooleanField(),
            # configured=True only
            'provider': serializers.CharField(required=False),
            'provider_display': serializers.CharField(required=False),
            'model_name': serializers.CharField(required=False),
            'full_model_name': serializers.CharField(required=False),
            # configured=False only
            'message': serializers.CharField(required=False),
        },
    )})
    @action(detail=False, methods=['get'], url_path='default')
    def get_default(self, request):
        """Get the default provider configuration for the current tenant."""
        # This endpoint can be accessed by any authenticated user (for AI features)
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise TenantContextRequired()

        from Tracker.models import TenantLLMProvider
        provider = TenantLLMProvider.objects.filter(
            tenant=tenant,
            is_default=True,
            is_enabled=True
        ).first()

        if not provider:
            # Fall back to any enabled provider
            provider = TenantLLMProvider.objects.filter(
                tenant=tenant,
                is_enabled=True
            ).first()

        if not provider:
            return Response({
                'configured': False,
                'message': 'No LLM provider configured for this tenant.'
            })

        return Response({
            'configured': True,
            'provider': provider.provider,
            'provider_display': provider.get_provider_display(),
            'model_name': provider.model_name,
            'full_model_name': provider.full_model_name,
        })
