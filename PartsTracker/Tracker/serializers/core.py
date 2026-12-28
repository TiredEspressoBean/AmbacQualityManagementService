# serializers/core.py - Core infrastructure (Users, Companies, Auth, Approvals, Audit Logs, Shared Mixins)
import uuid

from auditlog.models import LogEntry
from dj_rest_auth.forms import AllAuthPasswordResetForm
from dj_rest_auth.serializers import LoginSerializer as BaseLoginSerializer
from dj_rest_auth.serializers import PasswordResetSerializer as BasePasswordResetSerializer
from dj_rest_auth.serializers import UserDetailsSerializer as BaseUserDetailsSerializer
from django.contrib.contenttypes.models import ContentType
from django.contrib.sites.shortcuts import get_current_site
from django.conf import settings
from django.db import models
from drf_spectacular.utils import extend_schema_field, inline_serializer
from rest_framework import serializers
from Tracker.serializers.fields import TenantScopedPrimaryKeyRelatedField

from Tracker.models.qms import RecordEdit
from Tracker.models.core import (
    User, Companies, UserInvitation, TenantGroup,
    # Approval workflow models
    ApprovalRequest, ApprovalResponse, ApprovalTemplate,
    Approval_Type, Approval_Status_Type, SequenceTypes
)

if 'allauth' in settings.INSTALLED_APPS:
    from allauth.account import app_settings as allauth_account_settings
    from allauth.account.adapter import get_adapter
    from allauth.account.forms import default_token_generator
    from allauth.account.utils import (filter_users_by_email, user_pk_to_url_str, user_username, )


# ===== BASE MIXINS =====

class TrimmedDecimalField(serializers.DecimalField):
    """DecimalField that drops trailing-zero padding on output.

    Django ``DecimalField(decimal_places=N)`` + DRF's string coercion emit
    fully-padded values ("250.0000", "10.5000"). That padding is storage
    precision, not something a reader wants to see. We keep the value an exact
    string (no float coercion → no precision loss) and just strip trailing
    zeros after the point: "250.0000"→"250", "10.5000"→"10.5", "1.2470"→"1.247".
    A value with no fractional part is left whole. Only affects representation;
    parsing/validation on write is unchanged, and the OpenAPI type stays
    ``string``/decimal, so no schema or frontend-type churn.
    """

    def to_representation(self, value):
        s = super().to_representation(value)
        if isinstance(s, str) and "." in s:
            s = s.rstrip("0").rstrip(".")
        return s


class SecureModelMixin(serializers.ModelSerializer):
    """Base serializer for SecureModel instances.

    Tenant safety: sets ``serializer_related_field`` so DRF auto-generates
    FK fields as ``TenantScopedPrimaryKeyRelatedField`` — these re-scope their
    lookup queryset to the current-request tenant, so a request body can't
    reference another tenant's row by PK. The scoped field no-ops on
    non-tenant target models (User, ContentType, …), so those are unaffected.

    This is why serializers should inherit ``SecureModelMixin`` instead of
    ``serializers.ModelSerializer`` directly. ``test_serializer_fk_tenant_scoping``
    guards against FK fields that bypass this.

    NOTE: this is now a concrete ``ModelSerializer`` subclass, not a bare
    mixin — declare it as the FIRST/sole serializer base. Listing
    ``serializers.ModelSerializer`` alongside it is redundant and (when listed
    before it) an MRO error.
    """

    serializer_related_field = TenantScopedPrimaryKeyRelatedField
    # Trim trailing-zero padding on every DecimalField output (see
    # TrimmedDecimalField). Applies to all serializers inheriting this base.
    serializer_field_mapping = {
        **serializers.ModelSerializer.serializer_field_mapping,
        models.DecimalField: TrimmedDecimalField,
    }

    def get_user_filtered_queryset(self, model_class):
        """Get queryset filtered for the requesting user"""
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            return model_class.objects.for_user(request.user)
        return model_class.objects.active()

    def validate(self, attrs):
        attrs = super().validate(attrs)
        self._validate_generic_fk_tenant(attrs)
        return attrs

    def _validate_generic_fk_tenant(self, attrs):
        """Block cross-tenant GenericForeignKey references.

        If the model has a `content_type`/`object_id` GFK and this request
        writes it, the referenced object must live in the current tenant.
        We look it up through the target's tenant-scoped manager, so an object
        in another tenant simply isn't found and is rejected — preventing a
        Document/Approval/etc. in tenant A from pointing at tenant B's row.
        Cheap no-op for serializers whose model has no GFK.
        """
        model_field_names = {f.name for f in self.Meta.model._meta.get_fields()}
        if 'content_type' not in model_field_names or 'object_id' not in model_field_names:
            return

        content_type = attrs.get('content_type')
        object_id = attrs.get('object_id')
        # On partial update, fall back to the stored values for whichever half
        # isn't being changed.
        if content_type is None and self.instance is not None:
            content_type = getattr(self.instance, 'content_type', None)
        if object_id in (None, '') and self.instance is not None:
            object_id = getattr(self.instance, 'object_id', None)
        if content_type is None or object_id in (None, ''):
            return

        target_model = content_type.model_class()
        if target_model is None:
            return
        # Only enforce for tenant-scoped targets — global models (User,
        # ContentType, …) have no tenant to cross.
        if not any(getattr(f, 'name', None) == 'tenant' for f in target_model._meta.get_fields()):
            return

        from Tracker.utils.tenant_context import current_tenant_var
        if current_tenant_var.get() is None:
            return  # No request/tenant context (management, shell) — skip.

        manager = getattr(target_model, 'objects', target_model._default_manager)
        if not manager.filter(pk=object_id).exists():
            raise serializers.ValidationError(
                {'object_id': 'Referenced object was not found in your tenant.'}
            )


class BulkOperationsMixin:
    """Mixin providing bulk operation methods"""

    def bulk_soft_delete(self, queryset, reason="serializer_bulk_delete"):
        """Perform bulk soft delete with audit logging"""
        request = self.context.get('request')
        actor = request.user if request else None
        return queryset.bulk_soft_delete(actor=actor, reason=reason)

    def bulk_restore(self, queryset, reason="serializer_bulk_restore"):
        """Perform bulk restore with audit logging"""
        request = self.context.get('request')
        actor = request.user if request else None
        return queryset.bulk_restore(actor=actor, reason=reason)


class DynamicFieldsMixin:
    """
    Mixin that allows field selection via ?fields=id,name,status query param.
    Reduces response payload size by only returning requested fields.

    Usage:
        1. Add mixin to your serializer (BEFORE ModelSerializer):
           class PartsSerializer(DynamicFieldsMixin, serializers.ModelSerializer):
               ...

        2. Override get_serializer_context in your ViewSet:
           def get_serializer_context(self):
               context = super().get_serializer_context()
               context['fields'] = self.request.query_params.get('fields')
               return context

        3. Call API with ?fields param:
           GET /api/parts/?fields=id,ERP_id,part_status
           GET /api/dispositions/?fields=id,current_state

    Note:
        - Field names must match serializer fields exactly
        - Invalid field names are silently ignored
        - If no fields param provided, all fields are returned (normal behavior)
        - Works with nested serializers - only top-level fields are filtered
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Get fields param from context (set by ViewSet)
        fields_param = self.context.get('fields') if self.context else None

        if fields_param:
            # Parse comma-separated field names
            requested_fields = set(f.strip() for f in fields_param.split(',') if f.strip())

            if requested_fields:
                # Get existing field names
                existing_fields = set(self.fields.keys())

                # Remove fields not in the requested set
                for field_name in existing_fields - requested_fields:
                    self.fields.pop(field_name)


# ===== USER & COMPANY SERIALIZERS =====

class AuthUserTenantGroupSerializer(serializers.Serializer):
    """Brief TenantGroup shape embedded in the auth-user payload."""
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)


class AuthUserWorkCenterMembershipSerializer(serializers.Serializer):
    """Brief WorkCenter membership embedded in the auth-user payload — the
    stations this user is eligible at. Drives the operator home's station-scope
    combobox. See Documents/WORK_CENTER_DESIGN.md."""
    id = serializers.UUIDField(read_only=True)
    work_center = serializers.UUIDField(read_only=True)
    work_center_name = serializers.CharField(read_only=True)
    work_center_code = serializers.CharField(read_only=True)
    work_center_kind = serializers.CharField(read_only=True)
    is_primary = serializers.BooleanField(read_only=True)


class AuthUserCompanySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class TenantAwareUserDetailsSerializer(BaseUserDetailsSerializer):
    """dj-rest-auth user-details payload + the fields the frontend needs.

    `UserDetailsView.retrieve` used to inject `is_staff` / `is_superuser`
    / `is_active` / `groups` into the response dict AFTER serialization,
    so drf-spectacular never emitted them and the generated frontend
    Zod schema stripped them during response validation — `authUser.
    groups` was always undefined in app code, silently breaking every
    group-based eligibility check (approval signature panels, staff
    affordances). Declaring them here puts them in the schema, which
    puts them in the Zod shape, which lets them through.
    """
    is_staff = serializers.BooleanField(read_only=True)
    is_superuser = serializers.BooleanField(read_only=True)
    is_active = serializers.BooleanField(read_only=True)
    groups = serializers.SerializerMethodField()
    work_center_memberships = serializers.SerializerMethodField()

    # allow_null is load-bearing: without it the schema marks default_shift as a
    # required non-null uuid and the generated zod client rejects /auth/user/ for
    # any un-rostered user (NULL default_shift) — they appear logged out.
    default_shift = serializers.PrimaryKeyRelatedField(read_only=True, allow_null=True)

    # The profile page read these off a hand-written type that the payload never
    # carried, so it showed the username, "—" and "No company assigned" for everyone.
    full_name = serializers.SerializerMethodField()
    date_joined = serializers.DateTimeField(read_only=True)
    parent_company = serializers.SerializerMethodField()

    class Meta(BaseUserDetailsSerializer.Meta):
        fields = BaseUserDetailsSerializer.Meta.fields + (
            'is_staff', 'is_superuser', 'is_active', 'groups', 'work_center_memberships',
            # Crew rostering — the scheduling calendar's "My crew" preset reads it.
            'default_shift',
            'full_name', 'date_joined', 'parent_company',
            # A customer (PORTAL) sees the portal, not the staff navigation.
            'user_type',
        )
        read_only_fields = BaseUserDetailsSerializer.Meta.read_only_fields + (
            'is_staff', 'is_superuser', 'is_active', 'groups', 'work_center_memberships',
            'default_shift', 'full_name', 'date_joined', 'parent_company', 'user_type',
            # Always the account's email (User.save), never edited on its own.
            'username',
        )

    def get_full_name(self, obj) -> str:
        return obj.get_full_name() or obj.get_username()

    @extend_schema_field(AuthUserCompanySerializer(allow_null=True))
    def get_parent_company(self, obj):
        company = getattr(obj, 'parent_company', None)
        return {'id': str(company.id), 'name': company.name} if company else None

    def _working_tenant(self):
        """The organisation the app is working in. /auth/ is tenant-exempt, so the
        middleware hasn't resolved it: resolve it the same way (header, session, …,
        membership-checked). None when there is none — never the home tenant by default,
        or someone working in B got A's roles and stations."""
        if '_working_tenant' not in self.context:
            from Tracker.middleware import TenantMiddleware
            request = self.context.get('request')
            tenant = getattr(request, 'tenant', None) if request is not None else None
            if tenant is None and request is not None:
                try:
                    tenant, _source = TenantMiddleware(lambda r: None)._resolve_tenant(
                        getattr(request, '_request', request))
                except Exception:  # noqa: BLE001 - a refused or unknown tenant is none
                    tenant = None
            self.context['_working_tenant'] = tenant
        return self.context['_working_tenant']

    @extend_schema_field(AuthUserTenantGroupSerializer(many=True))
    def get_groups(self, obj):
        """Tenant-scoped groups (UserRole memberships) in the working organisation."""
        tenant = self._working_tenant()
        if tenant is None or not hasattr(obj, 'get_tenant_groups'):
            return []
        return [{'id': str(g.id), 'name': g.name} for g in obj.get_tenant_groups(tenant)]

    @extend_schema_field(AuthUserWorkCenterMembershipSerializer(many=True))
    def get_work_center_memberships(self, obj):
        """The user's WorkCenter eligibility rows in the current tenant.
        Powers the operator home's station-scope combobox (Phase 2 of
        Documents/WORK_CENTER_DESIGN.md).

        In the working organisation (_working_tenant), none when there is none."""
        tenant = self._working_tenant()
        if tenant is None:
            return []
        tenant_id = tenant.id
        memberships = (
            obj.work_center_memberships
            .filter(tenant_id=tenant_id, work_center__is_current_version=True)
            .select_related('work_center')
            .order_by('-is_primary', 'work_center__code')
        )
        return [
            {
                'id': str(m.id),
                'work_center': str(m.work_center_id),
                'work_center_name': m.work_center.name,
                'work_center_code': m.work_center.code,
                'work_center_kind': m.work_center.kind,
                'is_primary': m.is_primary,
            }
            for m in memberships
        ]


USER_PLATFORM_FIELDS = ('is_staff', 'is_superuser', 'is_active', 'user_permissions', 'groups')


class UserWriteRules:
    """The one rule for writing a User through any serializer.

    is_staff / is_superuser / is_active / user_permissions / groups are never written
    here (every User serializer lists them read-only): platform rights are the platform
    admin's, and a tenant suspends a MEMBERSHIP, never the account. The email belongs to
    the account: changing another member's email and then using Forgot password takes the
    account over, so only the person themselves or a superuser changes it. The username
    follows it (User.save) and is read-only everywhere.
    """

    def validate(self, attrs):
        request = self.context.get('request')
        instance = self.instance
        # One account per email, on create and on an email change (services/core/user).
        # The username isn't written here: it is always the email (User.save).
        from Tracker.services.core.user import EMAIL_TAKEN, company_refusal, email_taken
        if instance is None and not (attrs.get('email') or '').strip():
            raise serializers.ValidationError({'email': "An email is required — it is how the person signs in."})
        for field in ('email',):
            if field in attrs and (instance is None or attrs[field] != getattr(instance, field)) \
                    and email_taken(attrs[field], exclude=instance):
                raise serializers.ValidationError({field: EMAIL_TAKEN})
        # A company of the person's home organisation (User.save's rule; a 400, not 500).
        if attrs.get('parent_company') is not None:
            refusal = company_refusal(instance, attrs['parent_company'],
                                      home_tenant_id=getattr(getattr(request, 'tenant', None), 'id', None))
            if refusal:
                raise serializers.ValidationError({'parent_company_id': refusal})
        if request is not None and instance is not None and not request.user.is_superuser \
                and instance.pk != request.user.pk:
            errors = {field: "Only the person themselves can change this."
                      for field in ('email',)
                      if field in attrs and attrs[field] != getattr(instance, field)}
            if errors:
                raise serializers.ValidationError(errors)
        return super().validate(attrs)


class UserSelectSerializer(serializers.ModelSerializer):
    """Simplified user serializer for dropdowns and selections"""
    full_name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ('id', 'username', 'first_name', 'last_name', 'email', 'full_name', 'is_active')
        read_only_fields = ('username', 'email', 'is_active')

    @extend_schema_field(serializers.CharField())
    def get_full_name(self, obj):
        full_name = f"{obj.first_name or ''} {obj.last_name or ''}".strip()
        return full_name or obj.username or obj.email or f"User {obj.id}"


class EmployeeSelectSerializer(serializers.ModelSerializer):
    """Employee selection serializer"""

    class Meta:
        model = User
        fields = ('id', 'first_name', 'last_name', 'email')
        read_only_fields = ('email',)


COMPANY_TYPE_REQUIRED = "Choose whether this company is a customer, a supplier or both."


class CompanySerializer(SecureModelMixin):
    """Company serializer with secure filtering.

    Companies is a VERSIONED controlled record. Any content edit
    (name, description, hubspot_api_id) routes through
    `create_new_version` so supplier qualification status changes
    create an auditable new version. Archiving goes through a plain
    save because it is a soft-delete, not a content change.
    """
    user_count = serializers.SerializerMethodField()

    class Meta:
        model = Companies
        fields = ('id', 'name', 'description', 'hubspot_api_id',
                  'default_outside_process_turnaround_days',
                  'default_core_fulfilment_mode', 'is_customer', 'is_supplier', 'address',
                  'requires_coc_on_shipment',
                  'user_count', 'created_at', 'updated_at', 'archived', 'version')
        read_only_fields = ('created_at', 'updated_at', 'version')

    # Fields whose edits are soft-delete / metadata only and should NOT
    # trigger a new version.
    #
    # `default_core_fulfilment_mode` joins the turnaround default for the same reason:
    # it records a commercial arrangement that changes when a contract is renegotiated,
    # not a controlled fact about the company. Forking a supplier-qualification version
    # every time an exchange programme is agreed would bury real qualification history
    # under sales terms.
    _NON_VERSIONING_FIELDS = frozenset({
        'archived',
        'default_outside_process_turnaround_days',
        'default_core_fulfilment_mode',
        # A paperwork preference agreed with the customer, like the two above.
        'requires_coc_on_shipment',
    })

    @extend_schema_field(serializers.IntegerField())
    def get_user_count(self, obj):
        return obj.users.filter(is_active=True).count()

    def validate(self, attrs):
        """A company is a customer, a supplier or both, chosen by whoever creates or
        edits it (user ruling 2026-12-03): no type is assumed. On create both flags must
        be sent; on an edit the result after the change must keep at least one."""
        attrs = super().validate(attrs)
        if self.instance is None:
            if 'is_customer' not in attrs and 'is_supplier' not in attrs:
                raise serializers.ValidationError({'is_customer': [COMPANY_TYPE_REQUIRED]})
            customer = attrs.get('is_customer', False)
            supplier = attrs.get('is_supplier', False)
        else:
            customer = attrs.get('is_customer', self.instance.is_customer)
            supplier = attrs.get('is_supplier', self.instance.is_supplier)
        if not (customer or supplier):
            raise serializers.ValidationError({'is_customer': [COMPANY_TYPE_REQUIRED]})
        return attrs

    def update(self, instance, validated_data):
        """Route content edits through `create_new_version`; let
        archive toggles through as a plain save."""
        from Tracker.services.core.versioning import apply_versioned_update
        return apply_versioned_update(
            instance, validated_data,
            non_versioning_fields=self._NON_VERSIONING_FIELDS,
            default_update=super().update,
        )


class CustomerSerializer(serializers.ModelSerializer):
    """Customer serializer with company info"""
    parent_company = CompanySerializer(read_only=True, allow_null=True)

    class Meta:
        model = User
        fields = ['username', 'first_name', 'last_name', 'email', 'is_staff', 'parent_company', 'id']
        read_only_fields = ['is_staff', 'username']


class UserDetailSerializer(UserWriteRules, serializers.ModelSerializer):
    """Detailed user serializer with company info"""
    parent_company = CompanySerializer(read_only=True, allow_null=True)
    parent_company_id = TenantScopedPrimaryKeyRelatedField(queryset=Companies.unscoped.all(), source='parent_company',
                                                           write_only=True, required=False)
    user_type = serializers.CharField(read_only=True)
    user_type_display = serializers.CharField(source='get_user_type_display', read_only=True)

    class Meta:
        model = User
        fields = (
            'id', 'username', 'first_name', 'last_name', 'email', 'is_staff', 'is_active', 'date_joined',
            'parent_company', 'parent_company_id', 'user_type', 'user_type_display')
        read_only_fields = ('date_joined', 'user_type', 'user_type_display', 'is_staff', 'is_active', 'username')


class TenantMinimalSerializer(serializers.Serializer):
    """Minimal tenant serializer for nested use"""
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    slug = serializers.SlugField(read_only=True)


class _UserListSerializer(serializers.ListSerializer):
    """Reads a page's groups, memberships and open invitations in one pass each, not
    three-plus queries per user (slow-page review 2026-12-02). Each answer matches the
    per-user method's; a user missing from a map falls back to it."""

    def to_representation(self, data):
        from django.db.models import Count
        from Tracker.models import TenantGroup, TenantMembership, UserInvitation
        items = list(data.all() if hasattr(data, 'all') else data)
        ids = [u.pk for u in items]
        request = self.context.get('request')
        page = {}
        if request is not None and ids:
            # The request's tenant (the organisation being administered), as get_groups.
            group_tenant = getattr(request, 'tenant', None)
            if group_tenant is not None:
                pairs = list(TenantGroup.objects.filter(tenant=group_tenant, role_assignments__user__in=ids)
                             .values_list('role_assignments__user', 'id').distinct())
                groups = {g.id: g for g in TenantGroup.objects.filter(id__in={gid for _u, gid in pairs})
                          .annotate(_user_count=Count('role_assignments__user', distinct=True))}
                by_user = {pk: [] for pk in ids}
                for user_id, group_id in pairs:
                    by_user[user_id].append(groups[group_id])
                page['groups'] = {pk: TenantGroupSerializer(sorted(gs, key=lambda g: g.name), many=True).data
                                  for pk, gs in by_user.items()}
            member_tenant = getattr(request, 'tenant', None)
            if member_tenant is not None:
                status = dict(TenantMembership.objects.filter(user__in=ids, tenant=member_tenant)
                              .values_list('user_id', 'status'))
                page['membership'] = {pk: status.get(pk) or 'NONE' for pk in ids}
            open_invites = {}
            for inv in (UserInvitation.objects.filter(user__in=ids, accepted_at__isnull=True)  # tenant-safe: by the user FK
                        .order_by('user_id', '-sent_at')):
                open_invites.setdefault(inv.user_id, inv)
            page['invitation'] = {pk: open_invites.get(pk) for pk in ids}
        self.child.context['user_page'] = page
        return super().to_representation(items)


class UserSerializer(UserWriteRules, SecureModelMixin):
    """Enhanced user serializer with company and permission info"""
    full_name = serializers.SerializerMethodField()
    parent_company = CompanySerializer(read_only=True, allow_null=True)
    parent_company_id = TenantScopedPrimaryKeyRelatedField(queryset=Companies.unscoped.all(), source='parent_company',
                                                           write_only=True, required=False, allow_null=True)
    groups = serializers.SerializerMethodField()
    # Tenant info (read-only)
    tenant = TenantMinimalSerializer(read_only=True, allow_null=True)
    # User type (INTERNAL/PORTAL)
    user_type = serializers.CharField(read_only=True)
    user_type_display = serializers.CharField(source='get_user_type_display', read_only=True)
    # Per-tenant membership status for the current request tenant. This is the
    # tenant-scoped activation state (driven by the bulk-activate endpoint),
    # distinct from the GLOBAL `is_active` account flag. Frontend status pills
    # should read THIS, not `is_active`.
    tenant_membership_status = serializers.SerializerMethodField()
    # Primary job role / position — drives the required-competency profile.
    job_role_name = serializers.SerializerMethodField()
    # Where an invitation stands: "pending" (sent, not accepted, in date), "expired", or
    # null when none was ever sent. "Pending invite" was read off last_login alone, so a
    # seeded or imported person who was never invited read as invited (Admin walk).
    invitation_state = serializers.SerializerMethodField()
    # Set up (a usable password): the one rule for which link the person gets — a reset
    # link if set up, an invitation if not (services/core/sign_in.is_set_up).
    is_set_up = serializers.SerializerMethodField()

    @extend_schema_field(serializers.BooleanField())
    def get_is_set_up(self, obj):
        from Tracker.services.core.sign_in import is_set_up
        return is_set_up(obj)

    @extend_schema_field(serializers.ChoiceField(choices=['pending', 'expired'], allow_null=True))
    def get_invitation_state(self, obj):
        from django.utils import timezone
        from Tracker.models import UserInvitation
        page = self.context.get('user_page', {}).get('invitation')
        if page is not None and obj.pk in page:
            inv = page[obj.pk]
        else:
            inv = (UserInvitation.objects.filter(user=obj, accepted_at__isnull=True)  # tenant-safe: by the user FK
                   .order_by('-sent_at').first())
        if inv is None:
            return None
        return 'pending' if inv.expires_at > timezone.now() else 'expired'

    class Meta:
        model = User
        list_serializer_class = _UserListSerializer
        fields = (
            'id', 'username', 'first_name', 'last_name', 'email', 'full_name', 'is_staff', 'is_active', 'date_joined',
            'last_login', 'parent_company', 'parent_company_id', 'contact_role', 'groups',
            'tenant', 'user_type', 'user_type_display', 'tenant_membership_status',
            'job_role', 'job_role_name', 'invitation_state', 'is_set_up',
            # Crew rostering: the shift this person works (drives the scheduling
            # calendar's crew lens + the solver's operator windows).
            'default_shift')
        read_only_fields = ('date_joined', 'last_login', 'full_name', 'tenant', 'user_type', 'user_type_display',
                            'tenant_membership_status', 'job_role_name', 'invitation_state', 'is_set_up',
                            'is_staff', 'is_active', 'username')
        extra_kwargs = {'password': {'write_only': True}}

    @extend_schema_field(serializers.CharField())
    def get_full_name(self, obj):
        """Get formatted full name or fallback to username/email"""
        full_name = f"{obj.first_name or ''} {obj.last_name or ''}".strip()
        return full_name or obj.username or obj.email or f"User {obj.id}"

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_job_role_name(self, obj):
        """Name of the user's assigned job role, or None."""
        return obj.job_role.name if obj.job_role_id else None

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    def get_groups(self, obj):
        """Get user groups (tenant-scoped)"""
        page = self.context.get('user_page', {}).get('groups')
        if page is not None and obj.pk in page:
            return page[obj.pk]
        # The request's tenant (the organisation being administered), not the viewer's
        # home tenant; with no request, the person's own.
        request = self.context.get('request')
        tenant = (getattr(request, 'tenant', None) if request else None) or getattr(obj, 'tenant', None)
        if hasattr(obj, 'get_tenant_groups') and tenant:
            return TenantGroupSerializer(obj.get_tenant_groups(tenant), many=True).data
        return []

    @extend_schema_field(serializers.ChoiceField(choices=['ACTIVE', 'SUSPENDED', 'NONE']))
    def get_tenant_membership_status(self, obj):
        """Membership status for the current REQUEST tenant (the org being
        administered): 'ACTIVE'/'SUSPENDED' from TenantMembership, or 'NONE' if
        there is no membership row. Falls back to the user's home tenant when
        there is no request-tenant context."""
        page = self.context.get('user_page', {}).get('membership')
        if page is not None and obj.pk in page:
            return page[obj.pk]
        request = self.context.get('request')
        tenant = getattr(request, 'tenant', None) if request else None
        if tenant is None:
            tenant = getattr(obj, 'tenant', None)
        if tenant is None:
            return 'NONE'
        from Tracker.models import TenantMembership
        status = (
            TenantMembership.objects
            .filter(user=obj, tenant=tenant)
            .values_list('status', flat=True)
            .first()
        )
        return status or 'NONE'


class UserInvitationSerializer(serializers.ModelSerializer):
    """Serializer for user invitations"""
    user_email = serializers.EmailField(source='user.email', read_only=True)
    user_name = serializers.SerializerMethodField()
    invited_by_name = serializers.SerializerMethodField()
    is_expired = serializers.BooleanField(read_only=True)
    is_valid = serializers.BooleanField(read_only=True)
    invitation_url = serializers.SerializerMethodField()

    class Meta:
        model = UserInvitation
        fields = (
            'id', 'user', 'user_email', 'user_name', 'invited_by', 'invited_by_name',
            'sent_at', 'expires_at', 'accepted_at', 'is_expired', 'is_valid',
            'accepted_ip_address', 'accepted_user_agent', 'invitation_url'
        )
        # Who it's for, who sent it and how long it lasts come from send / resend only:
        # a PATCH re-pointed an invitation at another account or kept a link alive
        # (security hotfix 12/17).
        read_only_fields = (
            'user', 'invited_by', 'expires_at',
            'sent_at', 'accepted_at', 'is_expired', 'is_valid',
            'accepted_ip_address', 'accepted_user_agent', 'token'
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_user_name(self, obj):
        """Get formatted user name"""
        if obj.user:
            return obj.user.get_full_name().strip() or obj.user.email
        return None

    # invited_by is SET_NULL, so this genuinely returns None once the staff
    # member who sent an invitation is deleted. Annotated non-null it generated a
    # required string, and the zod client rejected the whole invitations
    # response the first time that happened -- in the browser only.
    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_invited_by_name(self, obj):
        """Get formatted invited_by name"""
        if obj.invited_by:
            return obj.invited_by.get_full_name().strip() or obj.invited_by.email
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_invitation_url(self, obj):
        """The signup link — only for a viewer who could send it (sign_in.
        invitation_link_refusal: add_user in the person's home organisation). It is a
        way into the account."""
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if user is None or not getattr(user, 'has_tenant_perm', None) or not user.has_tenant_perm('add_user'):
            return None
        from Tracker.services.core.sign_in import (
            invitation_link_refusal, invitation_refusal, invitation_url)
        if invitation_link_refusal(obj.user, issuer=user, tenant=getattr(request, 'tenant', None)):
            return None
        # A link that wouldn't work when used (accepted, replaced, its issuer gone) isn't
        # handed out to copy.
        if invitation_refusal(obj):
            return None
        return invitation_url(obj)


# ===== AUTHENTICATION & PASSWORD RESET SERIALIZERS =====

class CustomAllAuthPasswordResetForm(AllAuthPasswordResetForm):
    def clean_email(self):
        """
        Invalid email should not raise error, as this would leak users
        for unit test: test_password_reset_with_invalid_email
        """
        email = self.cleaned_data["email"]
        email = get_adapter().clean_email(email)
        self.users = filter_users_by_email(email, is_active=True)
        return self.cleaned_data["email"]

    def save(self, request, **kwargs):
        current_site = get_current_site(request)
        email = self.cleaned_data['email']
        token_generator = kwargs.get('token_generator', default_token_generator)

        from django.template.loader import select_template
        try:
            template_names = ['account/email/password_reset_key_message.html',
                              'account/email/password_reset_key_message.txt', ]
            template = select_template(template_names)
            print(f" Allauth will use template: {template.origin.name}")
        except Exception as e:
            print(f" Template selection error: {e}")

        frontend_url = getattr(settings, 'FRONTEND_URL', 'http://localhost:5173')

        for user in self.users:
            temp_key = token_generator.make_token(user)
            uid = user_pk_to_url_str(user)

            # Custom URL pointing to your frontend
            custom_url = f"{frontend_url}/reset-password/{uid}/{temp_key}/"

            context = {'current_site': current_site, 'user': user,
                       'site_name': getattr(settings, 'SITE_NAME', 'UQMES'),
                       'password_reset_url': custom_url,
                       'request': request, 'token': temp_key, 'uid': uid, }
            if (allauth_account_settings.AUTHENTICATION_METHOD != allauth_account_settings.AuthenticationMethod.EMAIL):
                context['username'] = user_username(user)

            get_adapter(request).send_mail('account/email/password_reset_key', email, context)

        return self.cleaned_data['email']


class PasswordResetSerializer(BasePasswordResetSerializer):
    @property
    def password_reset_form_class(self):
        """Force use of our custom form instead of the default AllAuth form"""
        return CustomAllAuthPasswordResetForm


class LoginSerializer(BaseLoginSerializer):
    """dj-rest-auth's login, plus the system-use notice acknowledgement. The login view
    enforces it when the tenant requires it (services/core/sign_in_notice.py)."""
    acknowledged_notice = serializers.BooleanField(required=False)


class TenantGroupSerializer(serializers.ModelSerializer):
    """Serializer for TenantGroup - used in approval workflows"""
    user_count = serializers.SerializerMethodField()

    class Meta:
        model = TenantGroup
        fields = ('id', 'name', 'description', 'user_count')

    @extend_schema_field({"type": "integer"})
    def get_user_count(self, obj):
        """Return count of users in this group via UserRole"""
        annotated = getattr(obj, '_user_count', None)  # a user list page counts them in one pass
        if annotated is not None:
            return annotated
        return obj.role_assignments.values('user').distinct().count()


# ===== AUDIT LOG SERIALIZERS =====

class AuditChangeSerializer(serializers.Serializer):
    field = serializers.CharField()
    old = serializers.CharField(allow_null=True)
    new = serializers.CharField(allow_null=True)


class _AuditLogListSerializer(serializers.ListSerializer):
    """Names a page's foreign-key values in one pass, not one query per entry."""

    def to_representation(self, data):
        from Tracker.services.core.audit_display import resolve_fk_names
        items = list(data.all() if hasattr(data, 'all') else data)
        self.child.context['audit_fk_names'] = resolve_fk_names(items)
        return super().to_representation(items)


class RecordEditSerializer(serializers.ModelSerializer):
    """A field correction and the reason given for it (RecordEdit): read-only."""
    edited_by_name = serializers.SerializerMethodField()

    class Meta:
        model = RecordEdit
        fields = ('id', 'content_type', 'object_id', 'field_name', 'old_value', 'new_value',
                  'reason', 'edited_by', 'edited_by_name', 'edited_at')
        read_only_fields = fields

    def get_edited_by_name(self, obj) -> str:
        u = obj.edited_by
        return (u.get_full_name() or u.username) if u else ''


class AuditLogSerializer(serializers.ModelSerializer):
    """Enhanced audit log serializer"""
    content_type_name = serializers.CharField(source='content_type.model', read_only=True)
    # The model in words ("Step execution", not "stepexecution"): what a list of
    # changes names a row's kind by (walk 2026-12-03).
    content_type_label = serializers.SerializerMethodField()
    actor_info = serializers.SerializerMethodField()
    # `changes` as words: foreign keys named ("Released By: Jennifer Walsh", not 187),
    # m2m changes as verbs, empty values dropped (services/core/audit_display).
    changes_display = serializers.SerializerMethodField()

    class Meta:
        model = LogEntry
        list_serializer_class = _AuditLogListSerializer
        fields = (
            'id', 'object_pk', 'object_repr', 'content_type', 'content_type_name', 'content_type_label',
            'actor', 'actor_info', 'remote_addr', 'timestamp', 'action', 'changes', 'changes_display')
        read_only_fields = ('id', 'timestamp', 'content_type_name', 'content_type_label', 'actor_info',
                            'changes_display')

    def get_content_type_label(self, obj) -> str:
        """The model's verbose name, capitalised; the raw model name if the model is gone."""
        model = obj.content_type.model_class() if obj.content_type_id else None
        if model is None:
            return obj.content_type.model if obj.content_type_id else ''
        return str(model._meta.verbose_name).capitalize()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Rows written before credentials were excluded still hold them; mask on read
        # rather than rewrite the trail.
        from Tracker.services.core.audit_visibility import mask_changes
        data['changes'] = mask_changes(data.get('changes'))
        # An access entry's payload records the accessor's export-control posture
        # (citizenship, US-person) and the file's details for an after-the-fact review.
        # It stays in the trail; the API shows what was done, not who the person is
        # (walk 2026-12-02: a document's history listed "User Citizenship: USA").
        if instance.action == LogEntry.Action.ACCESS:
            raw = data.get('changes') if isinstance(data.get('changes'), dict) else {}
            data['changes'] = {'action_type': raw.get('action_type')}
        return data

    @extend_schema_field(AuditChangeSerializer(many=True))
    def get_changes_display(self, obj):
        from dataclasses import asdict
        from Tracker.services.core.audit_display import display_changes, resolve_fk_names
        names = self.context.get('audit_fk_names')
        if names is None:
            names = resolve_fk_names([obj])
        return [asdict(c) for c in display_changes(obj, names)]

    # Declared as a bare object, the generated client parsed it to `{}` — every key
    # stripped — so the audit log, Recent changes and record history all read the
    # author as "System". It is the user's select shape.
    @extend_schema_field(UserSelectSerializer(allow_null=True))
    def get_actor_info(self, obj):
        if obj.actor:
            return UserSelectSerializer(obj.actor).data
        return None


class LogEntrySerializer(serializers.ModelSerializer):
    """Legacy log entry serializer"""
    content_type_name = serializers.CharField(source="content_type.model", read_only=True)

    class Meta:
        model = LogEntry
        fields = ["id", "object_pk", "object_repr", "content_type_name", "actor", "remote_addr", "timestamp", "action",
                  "changes"]


# ===== CONTENT TYPE SERIALIZERS =====

class ContentTypeSerializer(serializers.ModelSerializer):
    """Content type serializer"""

    class Meta:
        model = ContentType
        fields = ['id', 'app_label', 'model']


# ===== BULK OPERATION SERIALIZERS =====

class BulkSoftDeleteSerializer(serializers.Serializer, BulkOperationsMixin):
    """Serializer for bulk soft delete operations"""
    ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)
    reason = serializers.CharField(max_length=200, default="bulk_admin_delete")

    def perform_bulk_delete(self, model_class):
        """Perform bulk soft delete using SecureManager"""
        ids = self.validated_data['ids']
        reason = self.validated_data['reason']

        queryset = model_class.objects.filter(id__in=ids)
        return self.bulk_soft_delete(queryset, reason)


class BulkRestoreSerializer(serializers.Serializer, BulkOperationsMixin):
    """Serializer for bulk restore operations"""
    ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)
    reason = serializers.CharField(max_length=200, default="bulk_admin_restore")

    def perform_bulk_restore(self, model_class):
        """Perform bulk restore using SecureManager"""
        ids = self.validated_data['ids']
        reason = self.validated_data['reason']

        queryset = model_class.all_objects.filter(id__in=ids, archived=True)
        return self.bulk_restore(queryset, reason)


# ===== APPROVAL WORKFLOW SERIALIZERS =====

class ApprovalTemplateSerializer(SecureModelMixin):
    """Approval template serializer.

    ApprovalTemplate is a VERSIONED controlled record. Any content edit
    routes through `create_new_version` so configuration changes create an
    auditable new version. Archiving goes through a plain save because it
    is a soft-delete, not a content change.
    """
    approval_type_display = serializers.CharField(source='get_approval_type_display', read_only=True)
    approval_flow_type_display = serializers.CharField(source='get_approval_flow_type_display', read_only=True)
    approval_sequence_display = serializers.CharField(source='get_approval_sequence_display', read_only=True)
    delegation_policy_display = serializers.CharField(source='get_delegation_policy_display', read_only=True)
    default_groups_info = serializers.SerializerMethodField()
    default_approvers_info = serializers.SerializerMethodField()
    escalate_to_info = serializers.SerializerMethodField()
    # Write-only narrative forwarded to `create_new_version` so PATCH
    # edits satisfy the ISO 9001 4.4 audit-trail check without forcing
    # the UI to expose a separate "reason" textarea. Falls back to a
    # generic descriptor when omitted.
    change_description = serializers.CharField(
        write_only=True, required=False, allow_blank=True,
        help_text="Reason for edit (audit trail). Defaults to a generic descriptor when omitted.",
    )

    class Meta:
        model = ApprovalTemplate
        fields = (
            'id', 'template_name', 'approval_type', 'approval_type_display',
            'default_groups', 'default_groups_info',
            'default_approvers', 'default_approvers_info',
            'default_threshold', 'auto_assign_by_role',
            'approval_flow_type', 'approval_flow_type_display',
            'delegation_policy', 'delegation_policy_display',
            'approval_sequence', 'approval_sequence_display', 'approval_stages',
            'is_default',
            'allow_self_approval',
            'default_due_days', 'escalation_days', 'escalate_to', 'escalate_to_info',
            'change_description',
            'created_at', 'updated_at', 'archived', 'version',
        )
        read_only_fields = ('created_at', 'updated_at', 'version')

    # Fields whose edits are soft-delete / metadata only and should NOT
    # trigger a new version.
    _NON_VERSIONING_FIELDS = frozenset({'archived'})

    approval_stages = serializers.ListField(
        child=serializers.DictField(), required=False,
        help_text="Ordered stages for a sequential template: "
                  "[{'users': [user ids], 'groups': [group ids]}, ...]. Ignored when parallel.")

    def validate_approval_stages(self, value):
        """Each stage names at least one user or group, all of this tenant."""
        from Tracker.models import TenantGroup, User
        request = self.context.get('request')
        tenant = getattr(request, 'tenant', None)
        cleaned = []
        from Tracker.services.core.tenant_membership import active_member_q
        for i, stage in enumerate(value or [], start=1):
            if not isinstance(stage, dict):
                raise serializers.ValidationError(f"Stage {i} isn't a list of approvers.")
            try:
                users = [int(u) for u in (stage.get('users') or [])]
            except (TypeError, ValueError):
                raise serializers.ValidationError(f"Stage {i} names a user by something other than their id.")
            groups = [str(g) for g in (stage.get('groups') or [])]
            try:
                [uuid.UUID(g) for g in groups]
            except ValueError:
                raise serializers.ValidationError(f"Stage {i} names a group by something other than its id.")
            if not users and not groups:
                raise serializers.ValidationError(f"Stage {i} has no approvers.")
            if tenant is not None:
                # Members here, wherever homed, not suspended (the one membership rule).
                found_u = set(User.objects.filter(active_member_q(tenant), id__in=users)
                              .values_list('id', flat=True))
                found_g = {str(g) for g in TenantGroup.objects.filter(  # tenant-safe: filtered by tenant
                    id__in=groups, tenant=tenant).values_list('id', flat=True)}
                if set(users) - found_u or set(groups) - found_g:
                    raise serializers.ValidationError(f"Stage {i} names someone outside this organization.")
            cleaned.append({'users': users, 'groups': groups})
        return cleaned

    @extend_schema_field(serializers.ListField())
    def get_default_groups_info(self, obj):
        return TenantGroupSerializer(obj.default_groups.all(), many=True).data

    @extend_schema_field(serializers.ListField())
    def get_default_approvers_info(self, obj):
        return UserSelectSerializer(obj.default_approvers.all(), many=True).data

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_escalate_to_info(self, obj):
        if obj.escalate_to:
            return UserSelectSerializer(obj.escalate_to).data
        return None

    def validate_is_default(self, value):
        # A type always has one default: it moves by making another template the
        # default, never by switching this one off.
        if self.instance is not None and self.instance.is_default and value is False:
            raise serializers.ValidationError(
                "This is the default for its approval type. Make another template of this "
                "type the default instead.")
        return value

    def create(self, validated_data):
        from Tracker.models import ApprovalTemplate
        from Tracker.services.core.approval_template import make_default
        wants_default = validated_data.pop('is_default', False)
        template = super().create(validated_data)
        # The first template of a type is its default whether asked or not.
        if wants_default or ApprovalTemplate.default_for(template.approval_type) is None:
            make_default(template)
        return template

    def update(self, instance, validated_data):
        """Route content edits through `create_new_version`; let
        archive toggles through as a plain save. Becoming the default is not a
        content edit: it moves the default flag, no new version."""
        from Tracker.services.core.approval_template import make_default
        from Tracker.services.core.versioning import apply_versioned_update
        wants_default = validated_data.pop('is_default', None)
        change_description = validated_data.pop(
            'change_description', None
        ) or "Edited via Approval Template form"
        updated = apply_versioned_update(
            instance, validated_data,
            non_versioning_fields=self._NON_VERSIONING_FIELDS,
            default_update=super().update,
            version_kwargs={'change_description': change_description},
        )
        if wants_default:
            make_default(updated)
        return updated


class ApprovalResponseSerializer(SecureModelMixin):
    """Approval response serializer"""
    approver_info = serializers.SerializerMethodField()
    delegated_to_info = serializers.SerializerMethodField()
    decision_display = serializers.CharField(source='get_decision_display', read_only=True)
    verification_method_display = serializers.CharField(source='get_verification_method_display', read_only=True)
    corrections = serializers.SerializerMethodField()

    class Meta:
        model = ApprovalResponse
        fields = (
            'id', 'approval_request', 'approver', 'approver_info',
            'decision', 'decision_display', 'decision_date', 'comments', 'corrections',
            'signature_data', 'signature_meaning', 'verified_at',
            'verification_method', 'verification_method_display',
            'delegated_to', 'delegated_to_info',
            'ip_address', 'self_approved',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = ('decision_date', 'verified_at', 'ip_address', 'created_at', 'updated_at', 'self_approved')

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_approver_info(self, obj):
        if obj.approver:
            return UserSelectSerializer(obj.approver).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_delegated_to_info(self, obj):
        if obj.delegated_to:
            return UserSelectSerializer(obj.delegated_to).data
        return None

    @extend_schema_field(inline_serializer(name='ApprovalResponseCorrection', many=True, fields={
        'field': serializers.CharField(),
        'old_value': serializers.CharField(),
        'new_value': serializers.CharField(),
        'reason': serializers.CharField(),
        'by': serializers.CharField(allow_null=True),
        'at': serializers.DateTimeField(),
    }))
    def get_corrections(self, obj):
        """An answer withdrawn or given again while the request was open (Corrections
        #17): each change, what it was, and why — oldest first."""
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import RecordEdit
        edits = (RecordEdit.objects  # tenant-safe: keyed to a scoped response
                 .filter(content_type=ContentType.objects.get_for_model(ApprovalResponse),
                         object_id=str(obj.id))
                 .select_related('edited_by').order_by('edited_at'))
        return [{'field': e.field_name, 'old_value': e.old_value, 'new_value': e.new_value,
                 'reason': e.reason,
                 'by': (e.edited_by.get_full_name() or e.edited_by.username) if e.edited_by_id else None,
                 'at': e.edited_at} for e in edits]


class ApproverAssignmentSerializer(serializers.ModelSerializer):
    """Serializer for approver assignments with full audit metadata"""
    user_info = serializers.SerializerMethodField()
    assigned_by_info = serializers.SerializerMethodField()
    assignment_source_display = serializers.CharField(source='get_assignment_source_display', read_only=True)

    class Meta:
        from Tracker.models import ApproverAssignment
        model = ApproverAssignment
        fields = (
            'id', 'user', 'user_info', 'is_required', 'sequence_order',
            'assignment_source', 'assignment_source_display',
            'assigned_by', 'assigned_by_info', 'assigned_at',
            'notified_at', 'reminder_count', 'last_reminder_at'
        )
        read_only_fields = fields

    @extend_schema_field(serializers.DictField())
    def get_user_info(self, obj):
        return UserSelectSerializer(obj.user).data

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_assigned_by_info(self, obj):
        if obj.assigned_by:
            return UserSelectSerializer(obj.assigned_by).data
        return None


class ApprovalRequestSerializer(SecureModelMixin):
    """Approval request serializer"""
    approval_number = serializers.CharField(read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    approval_type_display = serializers.CharField(source='get_approval_type_display', read_only=True)
    flow_type_display = serializers.CharField(source='get_flow_type_display', read_only=True)
    requested_by_info = serializers.SerializerMethodField()
    # Full assignment info with audit metadata
    approver_assignments_info = serializers.SerializerMethodField()
    # Backward-compatible simple lists
    required_approvers_info = serializers.SerializerMethodField()
    optional_approvers_info = serializers.SerializerMethodField()
    approver_groups_info = serializers.SerializerMethodField()
    responses = ApprovalResponseSerializer(many=True, read_only=True)
    pending_approvers = serializers.SerializerMethodField()
    content_object_info = serializers.SerializerMethodField()
    content_object_display = serializers.SerializerMethodField()
    is_overdue = serializers.SerializerMethodField()
    can_self_approve = serializers.SerializerMethodField(
        help_text="The viewer requested this and may decide it themselves (with a "
                  "justification): the template allows it, or nobody else can approve it.")
    # Sequential requests: the stages, in order, with the open one marked; and why the
    # viewer can't answer yet when it's their turn that hasn't come.
    stages = serializers.SerializerMethodField(
        help_text="Sequential only: [{number, open, done, members: [{kind: user|group, id, "
                  "name, status, for_group, on_behalf_of, delegation_reason}]}]. Null for a "
                  "parallel request.")
    delegations = serializers.SerializerMethodField(
        help_text="Hand-offs: [{delegate: user id, on_behalf_of: the delegator's name, "
                  "reason}] — shown as 'B — on behalf of A'.")

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    def get_delegations(self, obj):
        from Tracker.services.core.approval import delegations
        return [{'delegate': uid, **d} for uid, d in delegations(obj).items()]
    turn_refusal = serializers.SerializerMethodField(
        help_text="Why the viewer can't answer yet ('Not your turn — waiting on ...'), when "
                  "they're an approver outside the open stage; null otherwise.")
    withdrawal_reason = serializers.SerializerMethodField(
        help_text="Why the requester withdrew it, when it was withdrawn.")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_withdrawal_reason(self, obj):
        if obj.status != 'CANCELLED':
            return None
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import RecordEdit
        edit = (RecordEdit.objects  # tenant-safe: keyed to a scoped request
                .filter(content_type=ContentType.objects.get_for_model(ApprovalRequest),
                        object_id=str(obj.id), field_name='status', new_value='CANCELLED')
                .order_by('-edited_at').first())
        return edit.reason if edit else None

    class Meta:
        model = ApprovalRequest
        fields = (
            'id', 'approval_number', 'content_type', 'object_id',
            'content_object_info', 'content_object_display', 'requested_by', 'requested_by_info',
            'reason', 'notes', 'status', 'status_display',
            'approval_type', 'approval_type_display',
            'flow_type', 'flow_type_display', 'sequence_type', 'threshold',
            'delegation_policy', 'escalation_day', 'escalate_to', 'due_date',
            # New: full assignment info with audit trail
            'approver_assignments_info',
            # Backward-compatible: simple user lists
            'required_approvers_info', 'optional_approvers_info',
            'approver_groups', 'approver_groups_info',
            'responses', 'pending_approvers',
            'is_overdue', 'can_self_approve', 'withdrawal_reason', 'stages', 'turn_refusal',
            'delegations',
            'requested_at', 'completed_at', 'created_at', 'updated_at', 'archived'
        )
        read_only_fields = (
            'approval_number', 'requested_at', 'completed_at',
            'created_at', 'updated_at', 'archived'
        )

    # Returns UserSelectSerializer's own output, so $ref it instead of
    # restating the shape -- this stays correct when that serializer changes.
    @extend_schema_field(UserSelectSerializer(allow_null=True))
    def get_requested_by_info(self, obj):
        if obj.requested_by:
            return UserSelectSerializer(obj.requested_by).data
        return None

    @extend_schema_field(serializers.ListField())
    def get_approver_assignments_info(self, obj):
        """Get full assignment info with audit metadata"""
        assignments = obj.approver_assignments.select_related('user', 'assigned_by').order_by('sequence_order', 'assigned_at')
        return ApproverAssignmentSerializer(assignments, many=True).data

    @extend_schema_field(serializers.ListField())
    def get_required_approvers_info(self, obj):
        """Get info for required approvers (backward-compatible)"""
        return UserSelectSerializer(obj.required_approvers, many=True).data

    @extend_schema_field(serializers.ListField())
    def get_optional_approvers_info(self, obj):
        """Get info for optional approvers (backward-compatible)"""
        return UserSelectSerializer(obj.optional_approvers, many=True).data

    @extend_schema_field(serializers.ListField())
    def get_approver_groups_info(self, obj):
        """Get info for approver groups (TenantGroup)"""
        groups = obj.approver_groups.all()
        return TenantGroupSerializer(groups, many=True).data

    @extend_schema_field(serializers.ListField())
    def get_pending_approvers(self, obj):
        """Get list of users who still need to approve"""
        pending = obj.get_pending_approvers()
        return UserSelectSerializer(pending, many=True).data

    @extend_schema_field({
        'type': 'object',
        'nullable': True,
        'required': ['type', 'id', 'str'],
        'properties': {
            # ContentType.model, the target's pk, and its __str__ -- the generic
            # link's display triple.
            #
            # `id` is ApprovalRequest.object_id, a CharField(max_length=36) so
            # the GFK can point at models with UUID pks. It is a string, not a
            # number -- declaring it integer made the zod client reject every
            # ApprovalRequests list response.
            'type': {'type': 'string'},
            'id': {'type': 'string'},
            'str': {'type': 'string'},
            # A receiving inspection report's lot: its page is where the request is
            # decided (accept with the sample unfinished).
            'material_lot_id': {'type': 'string', 'nullable': True},
            # Where the request is decided, when that's a page of its own (a life-limit
            # extension: the tool's or part's Life section).
            'page': {'type': 'string', 'nullable': True},
        },
    })
    def get_content_object_info(self, obj):
        """Get basic info about the linked content object"""
        if obj.content_object:
            # Return basic info - type and ID
            lot_id = getattr(obj.content_object, 'material_lot_id', None)
            return {
                'type': obj.content_type.model,
                'id': obj.object_id,
                # The inbox's title: what an extension asks, not the tracking's count.
                'str': self.get_content_object_display(obj),
                'material_lot_id': str(lot_id) if lot_id else None,
                'page': self._decided_on(obj.content_object),
            }
        return None

    @staticmethod
    def _decided_on(target):
        """The page an approval on `target` is decided on, when it has one of its own."""
        if type(target).__name__ != 'LifeTracking':
            return None
        from Tracker.services.life_tracking.extension import item_page
        return item_page(target)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_content_object_display(self, obj):
        """Human-readable string for the linked content object."""
        if obj.content_object:
            if obj.approval_type == 'LIFE_LIMIT_EXTENSION':
                # What's asked, not the tracking's count: "GW Die life: raise to 4".
                from Tracker.services.life_tracking.extension import request_title
                return request_title(obj.content_object)
            return str(obj.content_object)
        return None

    @extend_schema_field(serializers.ListField(child=serializers.DictField(), allow_null=True))
    def get_stages(self, obj):
        if obj.sequence_type != 'SEQUENTIAL':
            return None
        from Tracker.services.core.approval_stages import describe
        return describe(obj)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_turn_refusal(self, obj):
        from Tracker.services.core.approval_stages import viewer_turn_refusal
        user = getattr(self.context.get('request'), 'user', None)
        if user is None or not user.is_authenticated:
            return None
        return viewer_turn_refusal(obj, user)

    @extend_schema_field(serializers.BooleanField())
    def get_can_self_approve(self, obj):
        from Tracker.services.core.approval import self_approval_permitted
        user = getattr(self.context.get('request'), 'user', None)
        if (user is None or not user.is_authenticated or obj.requested_by_id != user.pk
                or obj.status != 'PENDING'):
            return False
        return self_approval_permitted(obj, user)

    @extend_schema_field(serializers.BooleanField())
    def get_is_overdue(self, obj):
        """Whether this approval request is past its due date."""
        return obj.is_overdue()
