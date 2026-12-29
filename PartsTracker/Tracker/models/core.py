"""
Base models and infrastructure for the Tracker app.

Contains:
- SecureQuerySet: QuerySet with soft delete, versioning, and audit logging
- SecureManager: Manager with filtering, security, and permissions
- SecureModel: Abstract base model with soft delete, timestamps, versioning
- User: Extended user model with company association
- Companies: Company/customer entity model
- Documents: Universal document storage with classification and version control
- ArchiveReason: Archive tracking for auditing
- UserInvitation: User invitation and onboarding model
- NotificationTask: Unified notification scheduling system
- ApprovalRequest/Response/Template: Approval workflow infrastructure
- Utility functions and enums (ClassificationLevel, part_doc_upload_path)
"""

import json
import os
from datetime import date

from auditlog.models import LogEntry
from django.contrib.auth.models import AbstractUser
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.utils import timezone
from uuid_utils.compat import uuid7


# =============================================================================
# TENANT MODEL - Must be defined before SecureModel
# =============================================================================

class Tenant(models.Model):
    """
    Represents a SaaS customer organization.

    Tenant is the top-level isolation boundary. All business data is scoped to a tenant.
    Note: Tenant ≠ Companies. Companies are the tenant's customers.
    """

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    name = models.CharField(max_length=100, help_text="Display name of the organization")
    slug = models.SlugField(unique=True, help_text="URL-safe identifier, immutable after creation")


    class Tier(models.TextChoices):
        STARTER = 'STARTER', 'Starter'
        PRO = 'PRO', 'Pro'
        ENTERPRISE = 'ENTERPRISE', 'Enterprise'

    class Status(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Active'
        TRIAL = 'TRIAL', 'Trial'
        SUSPENDED = 'SUSPENDED', 'Suspended'
        PENDING_DELETION = 'PENDING_DELETION', 'Pending Deletion'

    tier = models.CharField(max_length=20, choices=Tier.choices, default=Tier.STARTER)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    is_active = models.BooleanField(default=True)  # Kept for backward compatibility
    is_demo = models.BooleanField(default=False, help_text="Demo tenant with reset capability")

    # Organization details
    logo = models.ImageField(
        upload_to='tenant_logos/',
        null=True,
        blank=True,
        help_text="Organization logo (recommended: 200x200 PNG)"
    )
    contact_email = models.EmailField(
        blank=True,
        help_text="Primary contact email for the organization"
    )
    contact_phone = models.CharField(
        max_length=30,
        blank=True,
        help_text="Primary contact phone number"
    )
    website = models.URLField(
        blank=True,
        help_text="Organization website URL"
    )
    address = models.TextField(
        blank=True,
        help_text="Organization mailing address"
    )
    default_timezone = models.CharField(
        max_length=50,
        default='UTC',
        help_text="The shop floor's clock (IANA, e.g. 'America/New_York'). Shift, break "
                  "and overtime windows are wall-clock time — 'we start at six' means six "
                  "on the wall — so they are resolved against THIS zone, not the "
                  "server's. Per tenant because a multi-tenant product has shops in "
                  "different zones and one settings.TIME_ZONE can only suit one."
    )

    # Shop practice, so the shop's setting (user ruling 2026-12-01): how long a received
    # lot may wait at receiving — held, or waiting for inspection — before it's overdue
    # on the "Needs you" list.
    receiving_grace_days = models.PositiveSmallIntegerField(
        default=1,
        help_text="Days a lot may wait at receiving (on hold, or for inspection) before "
                  "it shows as overdue.")

    class ChangeControlMode(models.TextChoices):
        SIMPLIFIED = 'SIMPLIFIED', 'Simplified'
        REGULATED = 'REGULATED', 'Regulated'

    change_control_mode = models.CharField(
        max_length=20,
        choices=ChangeControlMode.choices,
        default=ChangeControlMode.SIMPLIFIED,
        help_text=(
            "SIMPLIFIED: PCO auto-approves at PCR approval and PCN "
            "auto-releases at implementation (ISO 9001 8.5.6). "
            "REGULATED: PCO requires explicit author + approve with "
            "separation of duties, PCR approval requires collected "
            "signatures, PCN requires explicit release "
            "(IATF 16949 8.5.6.1 / AS9100D 8.5.6)."
        ),
    )

    # Status tracking
    status_changed_at = models.DateTimeField(null=True, blank=True)
    trial_ends_at = models.DateTimeField(null=True, blank=True, help_text="Trial expiration date")

    # SSO / Identity configuration
    allowed_domains = models.JSONField(
        default=list,
        blank=True,
        help_text="Email domains for automatic SSO tenant matching, e.g. ['acme.com', 'acme.co.uk']"
    )

    # Timestamps - stored as UTC
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)
    settings = models.JSONField(default=dict, blank=True, help_text="Tenant-specific configuration")

    class Meta:
        ordering = ['name']
        verbose_name = 'Tenant'
        verbose_name_plural = 'Tenants'
        permissions = [
            ("full_tenant_access", "Has full visibility to all tenant data (without this, users only see data related to their orders)"),
            # Audit trail access
            ("view_auditlog", "Can view audit log entries"),
            ("export_auditlog", "Can export audit log data"),
            # Export control management
            ("verify_export_control", "Can verify export control compliance"),
            ("change_export_classification", "Can change export classification"),
            # Data export
            ("export_data", "Can export data from the system"),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # Enforce immutable slug after creation
        if self.pk:
            old = Tenant.objects.filter(pk=self.pk).values_list('slug', flat=True).first()
            if old and old != self.slug:
                raise ValueError("Tenant slug cannot be changed after creation")
        super().save(*args, **kwargs)


# =============================================================================
# TENANT LLM PROVIDER - Per-tenant LLM configuration with encrypted API keys
# =============================================================================

class TenantLLMProvider(models.Model):
    """
    LLM provider configuration for a tenant.

    Stores API keys (encrypted) and model preferences for each LLM provider.
    Tenants can configure multiple providers and set one as default.

    Supported providers:
    - ollama: Local/self-hosted models (no API key needed, just base_url)
    - openai: OpenAI API (GPT-4, etc.)
    - anthropic: Anthropic API (Claude models)
    """

    class Provider(models.TextChoices):
        OLLAMA = 'ollama', 'Ollama (Local/Self-hosted)'
        OPENAI = 'openai', 'OpenAI'
        ANTHROPIC = 'anthropic', 'Anthropic'

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)

    tenant = models.ForeignKey(
        'Tenant',
        on_delete=models.CASCADE,
        related_name='llm_providers'
    )

    provider = models.CharField(
        max_length=20,
        choices=Provider.choices,
        help_text="LLM provider type"
    )

    is_default = models.BooleanField(
        default=False,
        help_text="Use this provider as the default for AI features"
    )

    is_enabled = models.BooleanField(
        default=True,
        help_text="Whether this provider configuration is active"
    )

    # Model configuration
    model_name = models.CharField(
        max_length=100,
        help_text="Model identifier (e.g., 'gpt-4o', 'claude-3-5-sonnet-20240620', 'llama3')"
    )

    # Ollama-specific: base URL for the Ollama server
    base_url = models.URLField(
        blank=True,
        default='',
        help_text="Base URL for Ollama server (e.g., 'http://localhost:11434')"
    )

    # Encrypted API key for cloud providers (OpenAI, Anthropic)
    # Uses django-encrypted-model-fields for automatic encryption/decryption
    from encrypted_model_fields.fields import EncryptedCharField
    api_key = EncryptedCharField(
        max_length=500,
        blank=True,
        default='',
        help_text="API key (encrypted at rest)"
    )

    # Timestamps
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'tracker_tenant_llm_provider'
        unique_together = [('tenant', 'provider')]
        ordering = ['-is_default', 'provider']
        verbose_name = 'Tenant LLM Provider'
        verbose_name_plural = 'Tenant LLM Providers'

    def __str__(self):
        default_marker = " (default)" if self.is_default else ""
        return f"{self.tenant.name} - {self.get_provider_display()}{default_marker}"

    def save(self, *args, **kwargs):
        # Ensure only one default per tenant
        if self.is_default:
            TenantLLMProvider.objects.filter(
                tenant=self.tenant,
                is_default=True
            ).exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)

    @property
    def full_model_name(self) -> str:
        """Returns the provider/model format used by LangGraph."""
        return f"{self.provider}/{self.model_name}"

    @property
    def has_api_key(self) -> bool:
        """Check if an API key is configured (without exposing the key)."""
        return bool(self.api_key)

    def get_config_for_langgraph(self) -> dict:
        """
        Get configuration dict for passing to LangGraph.

        Returns a dict suitable for the 'configurable' parameter.
        """
        config = {
            'model': self.full_model_name,
        }

        if self.provider == self.Provider.OLLAMA:
            if self.base_url:
                config['ollama_base_url'] = self.base_url
        elif self.provider == self.Provider.OPENAI:
            if self.api_key:
                config['openai_api_key'] = self.api_key
        elif self.provider == self.Provider.ANTHROPIC:
            if self.api_key:
                config['anthropic_api_key'] = self.api_key

        return config


# =============================================================================
# FACILITY MODEL - Multi-site support within a tenant
# =============================================================================

class Facility(models.Model):
    """
    Physical facility/plant within a tenant.

    Enables multi-facility deployments where:
    - Data can be scoped to specific facilities
    - Users can have different roles at different facilities
    - Reports can be filtered by facility

    For single-facility tenants, this model is optional (UserRole.facility can be null).
    """

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)

    tenant = models.ForeignKey(
        'Tenant',
        on_delete=models.CASCADE,
        related_name='facilities'
    )

    name = models.CharField(max_length=100, help_text="Display name (e.g., 'Plant A')")
    code = models.CharField(max_length=20, help_text="Short code (e.g., 'PLANT-A', 'MFG-01')")

    address = models.TextField(blank=True)
    tz = models.CharField(max_length=50, default='UTC', help_text="IANA timezone (e.g., 'America/New_York')")

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'tracker_facility'
        unique_together = [('tenant', 'code')]
        ordering = ['name']
        verbose_name = 'Facility'
        verbose_name_plural = 'Facilities'

    def __str__(self):
        return f"{self.name} ({self.code})"


# =============================================================================
# TENANT GROUP MODEL - Tenant-scoped groups with customizable permissions
# =============================================================================

class TenantGroup(models.Model):
    """
    Tenant-scoped groups for organizing users with customizable permissions.

    Permissions control BOTH actions AND data visibility:
    - Action permissions: add_orders, change_parts, delete_qualityreports, etc.
    - Data-scoping permissions: view_orders (all) vs view_own_orders (relationship-filtered)

    A user can have different groups in different tenants:
    - QA Manager in Tenant A (full data access)
    - Customer in Tenant B (sees only their orders)

    Groups can be preset (seeded from presets.py) or custom (created by tenant admin).
    """

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)

    tenant = models.ForeignKey(
        'Tenant',
        on_delete=models.CASCADE,
        related_name='custom_groups'
    )

    name = models.CharField(max_length=100, help_text="Display name")
    description = models.TextField(blank=True)

    # Granular permissions - determines action permissions (what they can do)
    permissions = models.ManyToManyField(
        'auth.Permission',
        blank=True,
        related_name='tenant_groups',
        help_text="Specific permissions for this group (customizable per tenant)"
    )

    # Track preset vs custom groups
    is_custom = models.BooleanField(
        default=False,
        help_text="True if created by tenant admin, False if seeded from presets"
    )
    # The preset this group was made from (GROUP_PRESETS key), blank for a custom one.
    # The deploy-time permission sync matches on it, never on the name: groups are
    # renamable, and a group named after a preset is not that preset.
    preset_key = models.CharField(
        max_length=50, blank=True, default="",
        help_text="GROUP_PRESETS key this group was seeded from; blank for a custom group"
    )

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'tracker_tenant_group'
        unique_together = [('tenant', 'name')]
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.tenant.slug})"

    def has_all_permissions(self):
        """Check if this group has all permissions (admin-level)."""
        from django.contrib.auth.models import Permission
        total_perms = Permission.objects.count()
        return self.permissions.count() >= total_perms


# =============================================================================
# USER ROLE MODEL - User's role assignment with facility/company scoping
# =============================================================================

class UserRole(models.Model):
    """
    User's role assignment within a tenant, with optional facility and company scoping.

    This is the core permission assignment model. A user can have multiple roles:
    - Different roles in different tenants (consultant working for multiple orgs)
    - Different roles in different facilities (operator at Plant A, manager at Plant B)
    - Customer role scoped to specific company (Boeing rep sees only Boeing orders)

    """

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)

    # Who
    user = models.ForeignKey(
        'User',
        on_delete=models.CASCADE,
        related_name='user_roles'
    )

    # What group/role
    group = models.ForeignKey(
        'TenantGroup',
        on_delete=models.CASCADE,
        related_name='role_assignments'
    )

    # Scoping (all optional - None means "all")
    facility = models.ForeignKey(
        'Facility',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='role_assignments',
        help_text="Null = access to all facilities in tenant"
    )

    company = models.ForeignKey(
        'Companies',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='customer_roles',
        help_text="For customer/external roles: which company they represent"
    )

    # Audit
    granted_at = models.DateTimeField(default=timezone.now, editable=False)
    granted_by = models.ForeignKey(
        'User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='roles_granted'
    )

    class Meta:
        db_table = 'tracker_user_role'
        unique_together = [('user', 'group', 'facility', 'company')]
        verbose_name = 'User Role'
        verbose_name_plural = 'User Roles'
        indexes = [
            models.Index(fields=['user', 'group']),
            models.Index(fields=['group', 'facility']),
        ]

    @property
    def tenant(self):
        """Tenant is derived from the group."""
        return self.group.tenant

    def __str__(self):
        parts = [f"{self.user.username} is {self.group.name}"]
        if self.facility:
            parts.append(f"@ {self.facility.name}")
        if self.company:
            parts.append(f"for {self.company.name}")
        return " ".join(parts)


class TenantMembership(models.Model):
    """Per-tenant membership — the source of truth for whether a user may
    access a given tenant.

    Multi-tenant access used to be *derived* (home ``User.tenant`` FK OR the
    existence of any ``UserRole`` in the tenant). That gave no way to suspend a
    user in ONE tenant without either hard-deleting their roles or flipping the
    GLOBAL ``User.is_active`` (which locks them out everywhere). This model makes
    membership explicit and independently suspendable per tenant:

      * ``User.is_active``   -> GLOBAL account switch (platform-level).
      * membership ``status`` -> per-tenant switch (tenant-admin level).

    NOT a ``SecureModel``: the tenant-isolation access check queries this table
    to DECIDE access, *before* the request's tenant ContextVar is established,
    so it must never be auto-scoped. It is always queried via ``objects`` with
    an explicit ``tenant=`` filter (see ``services.core.tenant_membership``).
    """

    class Status(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Active'
        SUSPENDED = 'SUSPENDED', 'Suspended'

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    user = models.ForeignKey(
        'User', on_delete=models.CASCADE, related_name='tenant_memberships'
    )
    tenant = models.ForeignKey(
        'Tenant', on_delete=models.CASCADE, related_name='memberships'
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.ACTIVE
    )
    is_home = models.BooleanField(
        default=False,
        help_text="User's home/primary tenant (mirrors their User.tenant FK)."
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspended_by = models.ForeignKey(
        'User', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='memberships_suspended'
    )

    class Meta:
        db_table = 'tracker_tenant_membership'
        unique_together = [('user', 'tenant')]
        verbose_name = 'Tenant Membership'
        verbose_name_plural = 'Tenant Memberships'
        indexes = [
            models.Index(fields=['user', 'tenant']),
            models.Index(fields=['tenant', 'status']),
        ]

    @property
    def is_active_membership(self) -> bool:
        return self.status == self.Status.ACTIVE

    def __str__(self):
        # Read in the audit log ("Recent changes"): names, not ids.
        return f"{self.user} @ {self.tenant} ({self.get_status_display()})"


class SecureQuerySet(models.QuerySet):
    """QuerySet with soft delete, versioning, audit logging, and export control filtering.

    Export control methods (chainable):
        .for_export_control(user)  - Filter by ITAR/EAR restrictions
        .for_classification(user)  - Filter by classification level
        .for_secure_access(user)   - Apply all security filters
    """

    def bulk_create(self, objs, *args, **kwargs):
        """Auto-inject tenant from the ContextVar on any obj in the batch
        that doesn't already have one. bulk_create bypasses `save()` so
        the SecureModel save-side auto-inject doesn't fire — handle it
        here. Callers who want a different tenant for a subset of rows
        can set `obj.tenant_id` explicitly before calling bulk_create.
        """
        from Tracker.utils.tenant_context import current_tenant_var
        tenant_id = current_tenant_var.get()
        if tenant_id is not None and any(
            f.name == 'tenant' for f in self.model._meta.get_fields()
        ):
            for obj in objs:
                if obj.tenant_id is None:
                    obj.tenant_id = tenant_id
        return super().bulk_create(objs, *args, **kwargs)

    def for_tenant(self, tenant):
        """Explicit tenant filter. Chainable off any manager (`unscoped`,
        `all_tenants`, or the auto-scoped `objects`). Useful for management
        commands and cross-tenant admin paths that know which tenant they
        want. Accepts a Tenant instance or a tenant id.
        """
        return self.filter(tenant=tenant)

    # =========================================================================
    # Export Control Filtering (ITAR/EAR/Classification)
    # =========================================================================

    def for_export_control(self, user):
        """
        Filter queryset to only include items the user can access
        based on export control regulations (ITAR/EAR).

        - Excludes ITAR-controlled items if user is not a US Person
        - Excludes EAR-controlled items based on citizenship/authorization
        - Logs all access denials for compliance auditing
        """
        from Tracker.services.export_control import ExportControlService, ExportControlDenialReason

        model = self.model
        model_name = model._meta.model_name

        has_itar = hasattr(model, 'itar_controlled')
        has_eccn = hasattr(model, 'eccn')

        if not has_itar and not has_eccn:
            return self

        queryset = self

        # ITAR filtering
        if has_itar:
            can_access_itar, denial_reason = ExportControlService.can_access_itar_data(user)
            if not can_access_itar:
                ExportControlService.log_access_denial(
                    user=user,
                    resource_type=model_name,
                    resource_id='<queryset_filter>',
                    reason=denial_reason,
                    additional_context={'filter_type': 'ITAR_BULK_EXCLUSION'}
                )
                queryset = queryset.exclude(itar_controlled=True)

        # EAR filtering
        if has_eccn:
            citizenship = getattr(user, 'citizenship', '')
            if citizenship in ExportControlService.EAR_DENIED_COUNTRIES:
                ExportControlService.log_access_denial(
                    user=user,
                    resource_type=model_name,
                    resource_id='<queryset_filter>',
                    reason=ExportControlDenialReason.EAR_DENIED_COUNTRY,
                    additional_context={'filter_type': 'EAR_COUNTRY_EXCLUSION', 'citizenship': citizenship}
                )
                queryset = queryset.exclude(
                    ~models.Q(eccn='') & ~models.Q(eccn__iexact='EAR99')
                )

        return queryset

    def for_classification(self, user):
        """
        Filter queryset to only include items at classification levels
        the user is authorized to access (PUBLIC, INTERNAL, CONFIDENTIAL, etc.).
        """
        from Tracker.services.export_control import ExportControlService

        model = self.model
        if not hasattr(model, 'classification'):
            return self

        accessible_levels = ExportControlService.get_accessible_classification_levels(user)
        return self.filter(classification__in=accessible_levels)

    def for_secure_access(self, user):
        """
        Apply all security filters: export control + classification.

        Usage:
            Documents.objects.for_tenant(tenant).for_secure_access(user)
        """
        return self.for_export_control(user).for_classification(user)

    # Tenant resolution: the perm checks below read the user's tenant as
    # `user._current_tenant` (set by TenantMiddleware), else their HOME tenant. A caller
    # outside a request (task, schedule, command) enters tenant_context(tenant) and sets
    # user._current_tenant = tenant first — as services/core/attention.needs_you does.
    # (User ruling 2026-12-01: this stays as is; callers set the tenant.)
    def for_user(self, user, include_archived=False):
        """
        Apply user-based filtering for data scoping.

        Data scoping logic:
        - Superuser: all data (optionally filtered by _current_tenant)
        - has view_{model} + full_tenant_access: all records of that type in tenant
        - has view_{model} only: filter by Order relationships (customer/viewers)
        - no view_{model} permission: no access

        The `full_tenant_access` permission grants visibility to all tenant data.
        Without it, users only see data related to their orders (via Order.customer
        and Order.viewers). This allows the same user to have different visibility
        in different tenants based on their group membership.

        Args:
            user: The user to filter for
            include_archived: If True, include soft-deleted records
        """
        model_name = self.model._meta.model_name

        # Start with archived filtering
        if include_archived:
            queryset = self
        else:
            queryset = self.active()

        # DocChunk has no tenant / classification / export-control fields of
        # its own — its visibility must mirror its parent Document's. Delegate
        # to Documents.for_user so chunks inherit tenant + classification +
        # export-control + relationship scoping in EVERY branch. Without this,
        # the full_tenant_access / superuser / staff branches below apply no
        # tenant filter (DocChunk.objects is unscoped because the model lacks a
        # `tenant` field), leaking chunk text across tenants via AI search.
        if model_name == 'docchunk':
            from Tracker.models import Documents
            accessible_doc_ids = Documents.objects.for_user(
                user, include_archived=include_archived
            ).values('id')
            return queryset.filter(doc_id__in=accessible_doc_ids)

        # Superuser bypasses all checks (but still apply security filters)
        if user.is_superuser:
            tenant = getattr(user, '_current_tenant', None)
            if tenant:
                queryset = queryset.filter(tenant=tenant)
            return self._apply_security_filters(queryset, user, model_name)

        # Staff get read-only access to any tenant (for support)
        # They bypass relationship-based filtering but still get security filters
        if user.is_staff:
            tenant = getattr(user, '_current_tenant', None)
            if tenant:
                queryset = queryset.filter(tenant=tenant)
            return self._apply_security_filters(queryset, user, model_name)

        # Check for view permission on this model
        # Django permissions are named view_{model_name} without trailing 's'
        view_perm = f'view_{model_name}'
        if not user.has_tenant_perm(view_perm):
            # No permission to view this model at all
            return queryset.none()

        # User can view this model - check if they have full tenant access
        if user.has_tenant_perm('full_tenant_access'):
            return self._apply_security_filters(queryset, user, model_name)

        # Has view permission but not full access - filter by Order relationships
        return self._filter_by_relationship(queryset, user, model_name)

    def _apply_security_filters(self, queryset, user, model_name):
        """Apply export control and classification filters."""
        queryset = queryset.for_export_control(user)
        if model_name in ['documents', 'docchunk']:
            queryset = queryset.for_classification(user)
        return queryset

    def _filter_by_relationship(self, queryset, user, model_name):
        """
        Filter queryset to records related to user's orders.

        Used for users without broad view permissions. Access is derived from
        Order.customer and Order.viewers - the source of truth for object-level
        access. Child models derive access via FK joins to Order.
        """
        from django.db.models import Q
        from django.contrib.contenttypes.models import ContentType

        # Models that support relationship-based filtering
        relationship_models = {'orders', 'parts', 'workorder', 'qualityreports',
                               'documents', 'docchunk', 'user', 'companies'}

        if model_name not in relationship_models:
            return queryset.none()

        def get_accessible_order_ids():
            from Tracker.models import Orders
            # tenant-safe: runs inside tenant-scoped request context with RLS enforced; customer/viewers scoping is user-identity-based
            return Orders.objects.filter(
                Q(customer=user) | Q(viewers=user)
            ).values_list('id', flat=True)

        if model_name == 'orders':
            return queryset.filter(Q(customer=user) | Q(viewers=user)).distinct()

        elif model_name == 'parts':
            return queryset.filter(
                Q(order__customer=user) | Q(order__viewers=user)
            ).distinct()

        elif model_name == 'workorder':
            return queryset.filter(
                Q(related_order__customer=user) | Q(related_order__viewers=user)
            ).distinct()

        elif model_name == 'qualityreports':
            return queryset.filter(
                Q(part__order__customer=user) | Q(part__order__viewers=user)
            ).distinct()

        elif model_name == 'documents':
            from Tracker.models import Orders, WorkOrder, Parts, PartTypes

            accessible_order_ids = get_accessible_order_ids()

            order_ct = ContentType.objects.get_for_model(Orders)
            workorder_ct = ContentType.objects.get_for_model(WorkOrder)
            part_ct = ContentType.objects.get_for_model(Parts)
            parttype_ct = ContentType.objects.get_for_model(PartTypes)

            # tenant-safe: filtering by accessible_order_ids (already derived from RLS-scoped query)
            accessible_workorder_ids = WorkOrder.objects.filter(
                related_order_id__in=accessible_order_ids
            ).values_list('id', flat=True)

            # tenant-safe: filtering by accessible_order_ids
            accessible_part_ids = Parts.objects.filter(
                order_id__in=accessible_order_ids
            ).values_list('id', flat=True)

            # tenant-safe: filtering by accessible_order_ids
            accessible_parttype_ids = PartTypes.objects.filter(
                parts__order_id__in=accessible_order_ids
            ).values_list('id', flat=True)

            # Additive: documents reachable via a secondary DocumentLink to any
            # accessible order/work-order/part/part-type. Mirrors the primary
            # GFK branches below so a *linked* doc is as visible as a
            # primary-attached one. tenant-safe: `.objects` auto-scopes, so a
            # link can never surface a document across tenants.
            from Tracker.models import DocumentLink
            linked_doc_ids = DocumentLink.objects.filter(  # tenant-safe: .objects auto-scopes; a link can't surface a cross-tenant doc
                archived=False,
            ).filter(
                Q(content_type=order_ct, object_id__in=[str(id) for id in accessible_order_ids]) |
                Q(content_type=workorder_ct, object_id__in=[str(id) for id in accessible_workorder_ids]) |
                Q(content_type=part_ct, object_id__in=[str(id) for id in accessible_part_ids]) |
                Q(content_type=parttype_ct, object_id__in=[str(id) for id in accessible_parttype_ids])
            ).values_list('document_id', flat=True)

            return queryset.filter(
                classification='PUBLIC'
            ).filter(
                Q(content_type=order_ct, object_id__in=[str(id) for id in accessible_order_ids]) |
                Q(content_type=workorder_ct, object_id__in=[str(id) for id in accessible_workorder_ids]) |
                Q(content_type=part_ct, object_id__in=[str(id) for id in accessible_part_ids]) |
                Q(content_type=parttype_ct, object_id__in=[str(id) for id in accessible_parttype_ids]) |
                Q(id__in=list(linked_doc_ids))
            ).distinct()

        elif model_name == 'docchunk':
            from Tracker.models import Documents
            accessible_doc_ids = Documents.objects.for_user(user).values_list('id', flat=True)
            return queryset.filter(doc_id__in=accessible_doc_ids)

        elif model_name == 'user':
            return queryset.filter(id=user.id)

        elif model_name == 'companies':
            if hasattr(user, 'parent_company') and user.parent_company:
                return queryset.filter(id=user.parent_company.id)
            return queryset.none()

        return queryset.none()

    def delete(self):
        """Soft delete all objects in queryset"""
        deleted_count = 0
        for obj in self:
            if not obj.archived:
                obj.delete()  # Calls model's delete() method
                deleted_count += 1
        return deleted_count, {}

    def bulk_soft_delete(self, actor=None, reason="bulk_operation"):
        """Fast bulk soft delete WITH audit logging"""
        objects_to_delete = list(self.filter(archived=False).values('id', 'pk'))
        if not objects_to_delete:
            return 0

        updated_count = self.filter(archived=False).update(deleted_at=timezone.now(), archived=True)

        if updated_count > 0:
            self._create_bulk_audit_logs(objects_to_delete, 'soft_delete_bulk', actor, reason)

        return updated_count

    def bulk_restore(self, actor=None, reason="bulk_restore"):
        """Bulk restore WITH audit logging"""
        objects_to_restore = list(self.filter(archived=True).values('id', 'pk'))
        if not objects_to_restore:
            return 0

        updated_count = self.filter(archived=True).update(deleted_at=None, archived=False)

        if updated_count > 0:
            self._create_bulk_audit_logs(objects_to_restore, 'restore_bulk', actor, reason)

        return updated_count

    def _create_bulk_audit_logs(self, object_list, action, actor=None, reason=""):
        """Create audit log entries for bulk operations"""
        if not object_list:
            return

        content_type = ContentType.objects.get_for_model(self.model)
        log_entries = []

        for obj_data in object_list:
            log_entries.append(
                LogEntry(content_type=content_type, object_pk=str(obj_data['pk']), object_id=obj_data['id'],
                         object_repr=f"{self.model.__name__} (id={obj_data['id']})", action=LogEntry.Action.UPDATE,
                         changes=json.dumps({'archived': [False, True] if 'delete' in action else [True, False],
                                             'bulk_operation': action, 'reason': reason}), actor=actor,
                         timestamp=timezone.now()))

        from Tracker.services.core.audit_visibility import stamp_entries
        stamp_entries(log_entries)   # bulk_create skips the pre_save stamp
        LogEntry.objects.bulk_create(log_entries)

    def hard_delete(self):
        """
        Hard delete is disabled until retention policy system with
        legal hold support is implemented.
        """
        raise NotImplementedError(
            "Hard delete disabled. Use soft delete (archive). "
            "Permanent deletion requires retention policy system with legal hold support."
        )

    # Basic filters
    def active(self):
        """Get non-archived objects"""
        # Some models (like DocChunk) don't have archived field
        model_fields = [f.name for f in self.model._meta.get_fields()]
        if 'archived' in model_fields:
            return self.filter(archived=False)
        return self

    def deleted(self):
        """Get archived objects"""
        return self.filter(archived=True)

    # Versioning filters
    def current_versions(self):
        """Get only current versions"""
        return self.filter(is_current_version=True)

    def effective(self):
        """Rows currently in force.

        Default: the latest version in each chain (`is_current_version=True`).
        Composites with an approval lifecycle (Processes, Steps, BOM, etc.)
        override on their own queryset to compose the status gate
        (e.g. `is_current_version=True AND status=APPROVED`).

        Consumers that want "the right version to use right now" should
        call `Model.objects.effective()` rather than manually filtering.
        """
        return self.current_versions()

    def all_versions(self):
        """Get all versions (current and old)"""
        return self

    # Combined filters
    def active_current(self):
        """Get active objects that are current versions"""
        return self.active().current_versions()


class TenantContextRequired(Exception):
    """Raised when a SecureManager query is attempted without a tenant
    ContextVar set. The caller must either:
      - Run inside a request (TenantMiddleware sets the ContextVar), or
      - Wrap the code in `tenant_context(tenant_id)` (Celery tasks,
        scripts that know the tenant), or
      - Use `Model.unscoped` (no filter) or `Model.all_tenants`
        (explicit cross-tenant, e.g. admin) instead of `Model.objects`.
    """


class SecureManager(models.Manager):
    """Unified manager with filtering, soft delete, versioning, and security.

    Auto-scopes queries by the current-request tenant when the ContextVar
    is set (see `Tracker.utils.tenant_context.current_tenant_var`). Raises
    TenantContextRequired if the ContextVar is unset — forcing every
    caller to either operate inside a request/tenant_context or use the
    explicit `unscoped` / `all_tenants` escape-hatch managers.
    """

    def get_queryset(self):
        from Tracker.utils.tenant_context import current_tenant_var

        qs = SecureQuerySet(self.model, using=self._db)

        # Only tenant-scoped models should hit this path. The SecureModel
        # `tenant` FK must exist on the concrete subclass.
        if not any(f.name == 'tenant' for f in self.model._meta.get_fields()):
            return qs

        tenant_id = current_tenant_var.get()
        if tenant_id is None:
            raise TenantContextRequired(
                f"{self.model.__name__}.objects query attempted without "
                f"tenant context. Use `tenant_context(tenant_id)`, run "
                f"inside a request, or switch to `{self.model.__name__}.unscoped` "
                f"or `{self.model.__name__}.all_tenants`."
            )
        return qs.filter(tenant_id=tenant_id)

    # User-based filtering delegates to queryset so the same logic is
    # available in chains (e.g. `Model.unscoped.for_tenant(t).for_user(u)`).
    def for_user(self, user, include_archived=False):
        return self.get_queryset().for_user(user, include_archived=include_archived)

    def for_tenant(self, tenant):
        return self.get_queryset().for_tenant(tenant)

    # Convenience methods that delegate to queryset
    def active(self):
        """Get active (non-archived) objects"""
        return self.get_queryset().active()

    def deleted(self):
        """Get archived objects"""
        return self.get_queryset().deleted()

    def current_versions(self):
        """Get only current versions"""
        return self.get_queryset().current_versions()

    def effective(self):
        """Rows currently in force. Delegates to queryset; composites
        override on their queryset to compose an approval-status gate."""
        return self.get_queryset().effective()

    def active_current(self):
        """Get active objects that are current versions"""
        return self.get_queryset().active_current()

    def for_user_current(self, user):
        """Get current versions filtered for user"""
        return self.for_user(user).current_versions()

    # Bulk operations
    def bulk_soft_delete(self, actor=None, reason="bulk_operation"):
        """Manager-level bulk soft delete"""
        return self.get_queryset().bulk_soft_delete(actor=actor, reason=reason)

    def bulk_restore(self, actor=None, reason="bulk_restore"):
        """Manager-level bulk restore"""
        return self.get_queryset().bulk_restore(actor=actor, reason=reason)

    # Versioning helpers
    def get_version_chain(self, root_id):
        """Get all versions of a particular object"""
        try:
            root = self.get(id=root_id)
            while root.previous_version:
                root = root.previous_version
            return root.get_version_history()
        except self.model.DoesNotExist:
            return []


class UnscopedSecureManager(models.Manager):
    """Manager that returns ``SecureQuerySet`` without auto-tenant-filtering.

    Used by ``unscoped`` and ``all_tenants`` so chains like
    ``Model.unscoped.for_user(user)`` and the archived-default filter in
    ``TenantScopedMixin.get_queryset`` keep working. Plain
    ``models.Manager`` would return a vanilla ``QuerySet`` that lacks
    ``for_user`` / ``active`` / ``for_tenant``.
    """

    def get_queryset(self):
        return SecureQuerySet(self.model, using=self._db)

    # Convenience methods mirror SecureManager so callers can chain.
    def for_user(self, user, include_archived=False):
        return self.get_queryset().for_user(user, include_archived=include_archived)

    def for_tenant(self, tenant):
        return self.get_queryset().for_tenant(tenant)

    def active(self):
        return self.get_queryset().active()

    def deleted(self):
        return self.get_queryset().deleted()


class SecureModel(models.Model):
    """
    Base model with soft delete, timestamps, versioning, tenant scoping, and audit logging.

    Timezone Convention:
        All DateTimeFields store UTC timestamps. Frontend is responsible for
        converting to user's local timezone for display. This ensures:
        - Consistent storage regardless of server location
        - Correct ordering across timezones
        - No ambiguity during DST transitions

    Timestamp Fields:
        - created_at: Set to UTC now on creation. Can be overridden for data imports.
        - updated_at: Automatically updated to UTC now on every save.
        - deleted_at: Set to UTC now on soft delete.

    PK gotcha — READ BEFORE WRITING `save()` OVERRIDES:
        `id` has `default=uuid7`, which Django calls at Python-instantiation
        time. That means `self.pk` is ALWAYS populated before save — even
        on a brand-new unsaved row. The common Django idioms for detecting
        an insert are WRONG for SecureModel subclasses:

            if not self.pk:          # always False — never fires
            if self.pk is None:      # always False — never fires
            if self.pk:              # always True — fires on insert too

        Use `self._state.adding` instead:

            if self._state.adding:   # True only on insert — correct

        This was a source of latent bugs in several `save()` overrides.
        If you're deciding whether a row is new, `_state.adding` is the
        only correct check.
    """

    # Primary key - UUIDv7 for time-ordered, globally unique IDs
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)

    # Tenant scoping - nullable for migration, all new records should have tenant
    tenant = models.ForeignKey(
        'Tenant',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        db_index=True,
        help_text="Tenant this record belongs to"
    )

    # External integration ID - for idempotent upserts from ERP, webhooks, etc.
    external_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        db_index=True,
        help_text="External system identifier for integration sync"
    )

    # Soft delete fields
    archived = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    # Timestamp fields - all stored as UTC
    # Using default=timezone.now allows override for data imports/tests
    # editable=False prevents accidental modification in forms/admin
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    # Versioning fields
    version = models.PositiveIntegerField(default=1)
    previous_version = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='next_versions')
    is_current_version = models.BooleanField(default=True)

    # Primary manager (will auto-scope by tenant in Phase 2b).
    objects = SecureManager()

    # Explicit no-tenant-filter manager for contexts that intentionally
    # run outside a request (management commands, data migrations, shell
    # sessions). Use this instead of `objects` when the code path has no
    # tenant ContextVar set and auto-scoping would raise.
    unscoped = UnscopedSecureManager()

    # Explicit cross-tenant manager for admin/superuser paths that need
    # to see records across all tenants (e.g., Django admin for support
    # staff). Semantically: "I know what I'm doing, show me everything."
    all_tenants = UnscopedSecureManager()

    # Fields whose save isn't an edit of the record; see save().
    _updated_at_ignores: frozenset = frozenset()

    class Meta:
        abstract = True
        # Both base and default managers point at `unscoped` so Django
        # internals (related-object descriptors, form-field queryset
        # generation, django-auditlog) don't trip the auto-scoping /
        # raise on `objects`. Application code explicitly writing
        # `Model.objects.xxx` gets the scoped and raise behavior.
        base_manager_name = 'unscoped'
        default_manager_name = 'unscoped'
        indexes = [
            models.Index(fields=['tenant', 'created_at']),
        ]

    def save(self, *args, **kwargs):
        """Auto-inject tenant from the ContextVar on initial save if the
        caller didn't supply one.

        Covers every creation path that goes through save() — `.objects.create()`,
        direct `Model(...).save()`, `get_or_create` / `update_or_create` on the
        create branch. bulk_create bypasses save(); that path is handled in
        SecureQuerySet.bulk_create.

        Guarded by `_state.adding` so re-saves don't clobber an intentionally
        assigned tenant (e.g., a management command that explicitly set
        `obj.tenant = other_tenant` then saved).

        Explicit `tenant=` (or `tenant_id=`) at construction always wins —
        this only fills in the gap when neither was provided and a tenant
        ContextVar is active.

        A save with `update_fields` also writes `updated_at`. auto_now only
        reaches the database when the field is in the list, so without this a
        targeted save (a status change, an archive) left "Last updated"
        unchanged. Bookkeeping fields a model lists in `_updated_at_ignores`
        (counters, last-run markers, caches, drafts) don't count as an edit: a
        save of only those leaves the timestamp alone.
        """
        if self._state.adding and self.tenant_id is None:
            from Tracker.utils.tenant_context import current_tenant_var
            tenant_id = current_tenant_var.get()
            if tenant_id is not None:
                self.tenant_id = tenant_id
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            fields = set(update_fields)
            if fields and 'updated_at' not in fields and not fields <= self._updated_at_ignores:
                kwargs['update_fields'] = [*update_fields, 'updated_at']
        super().save(*args, **kwargs)

    def delete(self, using=None, keep_parents=False):
        """Soft delete - django-auditlog will automatically log this"""
        if self.archived:
            return

        self.archived = True
        self.deleted_at = timezone.now()
        self.save(using=using)

    def archive(self, reason="user_request", user=None, notes=""):
        """
        Archives the object with a specific reason for audit trail.

        Args:
            reason (str): Archive reason code
            user (User): The user responsible for the archive action
            notes (str): Additional notes explaining the archive
        """
        if self.archived:
            return

        # Perform the soft delete
        self.delete()

        # Create archive reason record for audit trail
        try:
            # ArchiveReason is defined later in this same file, so we need to handle circular reference
            # Get it from the current module after it's defined
            ArchiveReason = globals().get('ArchiveReason')
            if ArchiveReason:
                content_type = ContentType.objects.get_for_model(self.__class__)
                ArchiveReason.objects.update_or_create(content_type=content_type, object_id=self.pk,
                                                       defaults={"reason": reason, "notes": notes, "user": user})
        except Exception:
            # If ArchiveReason model doesn't exist or other issues,
            # still complete the archive operation
            pass

    def restore(self):
        """Restore soft-deleted object"""
        if not self.archived:
            return

        self.archived = False
        self.deleted_at = None
        self.save()

    def hard_delete(self, using=None, keep_parents=False):
        """
        Hard delete is disabled until retention policy system with
        legal hold support is implemented.

        For gov contractor compliance, permanent deletion cannot occur
        without legal hold checks in place.
        """
        raise NotImplementedError(
            "Hard delete disabled. Use soft delete (archive). "
            "Permanent deletion requires retention policy system with legal hold support."
        )

    # Fields that must not be copied forward when versioning — the new
    # version is a fresh row that gets its own id/timestamps/soft-delete
    # state, and we rewrite version / previous_version / is_current_version
    # ourselves below.
    _VERSIONING_EXCLUDE_FIELDS = (
        'id',
        'created_at',
        'archived',
        'deleted_at',
        'version',
        'previous_version',
        'is_current_version',
    )

    # Opt-in versioning flag. Default False: SecureModel subclasses are
    # NOT versioned and calling `create_new_version` raises. The ~22
    # controlled-document / spec models per VERSIONING_ARCHITECTURE.md
    # set `_is_versioned = True` on their class to opt in. Composites
    # that override `create_new_version` (Processes, BOM, etc.) also set
    # the flag so their `super().create_new_version(...)` call doesn't
    # hit the gate.
    _is_versioned: bool = False

    def create_new_version(self, *, user=None, change_description=None, supersede_source=True, **field_updates):
        """Create a new version of this row and return it.

        Atomic: the old row's `is_current_version` flip and the new row's
        insert happen in one transaction, with a `SELECT FOR UPDATE` lock
        on the old row to block write-skew under concurrent calls.

        `supersede_source=True` (default) flips the source row's
        `is_current_version=False` — the new row replaces the old. Pass
        `False` when forking a DRAFT proposal that doesn't yet replace
        the source (multi-PCR change-control flow); the source stays
        live until a downstream "promote" step actually supersedes it.

        Fires the `revision_created` signal on success so downstream
        consumers (webhooks, analytics, training-requirement auto-creation,
        AI change-summary generation, etc.) can subscribe without
        monkey-patching composite service functions.

        Args:
            user: User triggering the revision (may be None for system/
                management-command calls). Forwarded to the signal only;
                not stored on the model row by default.
            change_description: Human narrative of what changed and why.
                Enforcement as "required" lives at the composite service
                layer (ISO/IATF audit expectation). Base allows None for
                legacy/internal callers.
            **field_updates: Field overrides for the new version. Anything
                not overridden is copied forward from the source row.

        Raises:
            ValueError: source is not the current version, or is archived.
            NotImplementedError: the model is not versioned (the class did
                not set `_is_versioned = True`). This is the default for
                SecureModel subclasses — only controlled-document / spec
                models opt in.
        """
        from django.db import transaction
        from Tracker.signals_versioning import revision_created

        if not type(self)._is_versioned:
            raise NotImplementedError(
                f"{type(self).__name__} is not a versioned model. "
                f"SecureModel's `create_new_version` requires opt-in via "
                f"`_is_versioned = True` on the class. This row records "
                f"transactional or operational data, not a controlled "
                f"specification - edit in place and rely on django-auditlog "
                f"for change history."
            )

        with transaction.atomic():
            # Re-read with a row lock to prevent two concurrent callers
            # from both observing is_current_version=True and both
            # creating a new v2.
            locked = type(self).all_tenants.select_for_update().get(pk=self.pk)

            # The "must be current" guard applies to superseding forks
            # — when the new version actually replaces the old. For
            # non-superseding forks (sibling proposals against a still-
            # live baseline, multi-PCR change-control flow), forking
            # from a non-current row is intentional.
            if supersede_source and not locked.is_current_version:
                raise ValueError("Can only create new versions from the current version")
            if locked.archived:
                raise ValueError("Cannot create a new version from an archived record")

            if supersede_source:
                locked.is_current_version = False
                locked.save(update_fields=['is_current_version', 'updated_at'])

            new_data = {}
            for field in self._meta.fields:
                if field.name in self._VERSIONING_EXCLUDE_FIELDS:
                    continue
                new_data[field.name] = getattr(locked, field.name)

            new_data.update(field_updates)
            new_data.update({
                'version': locked.version + 1,
                'previous_version': locked,
                'is_current_version': True,
            })

            # If the model has a `change_description` concrete field
            # (e.g. Processes), write the caller's narrative there for
            # audit persistence. Check `field_updates` (caller's explicit
            # overrides), not `new_data` (which contains the scalar copy
            # from the old row — would overwrite with the old row's
            # stale change_description otherwise).
            if (
                change_description is not None
                and 'change_description' not in field_updates
                and any(f.name == 'change_description' for f in self._meta.fields)
            ):
                new_data['change_description'] = change_description

            # Sync our in-memory copy so the caller's `self` reflects the
            # now-historical state — only when we actually flipped it.
            if supersede_source:
                self.is_current_version = False

            new_version = type(self).objects.create(**new_data)

            # Carry forward GenericRelation-attached Documents (controlled
            # drawings, SOPs, specs) so the new version starts with the same
            # attachment set. Unchanged attachments keep their approval status
            # forward — see `clone_current_documents`. Runs inside the atomic
            # block so a copy failure rolls back the whole version creation.
            # Gated on the model actually declaring a `documents`
            # GenericRelation, so the many versioned models with none don't
            # pay for a wasted query. Centralizing here (rather than in each
            # composite service) means every versioned model — leaf or
            # composite, present or future — carries Documents forward
            # uniformly and none can silently regress.
            from django.contrib.contenttypes.fields import GenericRelation
            if any(
                isinstance(f, GenericRelation)
                and getattr(f.related_model, '_meta', None) is not None
                and f.related_model._meta.model_name == 'documents'
                for f in self._meta.private_fields
            ):
                from Tracker.services.core.documents import clone_current_documents
                clone_current_documents(source=locked, target=new_version)

            # Forward secondary DocumentLinks pointing AT this entity onto the
            # new version, so a document linked to "this part type / process /
            # step" stays associated as the entity revs (the primary-GFK case
            # is handled by clone_current_documents above). Copy, not move —
            # the old version retains its links for history. One indexed query;
            # a no-op for the common case of no inbound links.
            from Tracker.services.core.documents import forward_target_links
            forward_target_links(old_target=locked, new_target=new_version)

            # Every other link to this row: re-pointed, copied or left on history as
            # its declared policy says (Tracker.services.core.version_links). A new
            # version is the same thing, updated — links used to stay on the old row
            # unless each model remembered to move them.
            from Tracker.services.core.version_links import apply_version_links
            apply_version_links(locked, new_version, supersede_source=supersede_source)

        # Emitted outside the transaction so handlers observe committed
        # state. Use send_robust so one misbehaving receiver can't abort
        # the version operation post-hoc.
        revision_created.send_robust(
            sender=type(new_version),
            old_version=locked,
            new_version=new_version,
            user=user,
            change_description=change_description,
        )
        return new_version

    def get_version_history(self):
        """The line of versions that were actually in force, oldest first — never a
        branch (user ruling and approval 2026-12-10, change-control hunt round 3, 6).

        The root is found through `previous_version`. The line's version in force is the
        one among the root's descendants that is current — and, on a model with a status,
        in force by its own rule (a class `VERSION_IN_FORCE` Q: an approved process, not
        an open draft) — never a temporary change. The line is that version walked back
        through its parents: each version has one, so abandoned, rejected and brought-up
        drafts never appear, and an open draft isn't history until it's approved. It
        followed the first successor of each node, so a branched process line could
        follow an abandoned draft and lose the version in force.

        Called on a version not on that line (an abandoned or in-progress draft, a
        temporary change): root → self through its own parents.

        Cycle-safe via `seen` sets — a corrupted `previous_version` loop won't hang."""
        model = type(self)

        def parents(v):
            line, seen = [v], {v.pk}
            while v.previous_version_id and v.previous_version_id not in seen:
                v = v.previous_version
                seen.add(v.pk)
                line.append(v)
            return list(reversed(line))

        root = parents(self)[0]
        # Every descendant of the root, breadth first.
        tree, frontier = {root.pk}, [root.pk]
        while frontier:
            children = set(model.all_tenants.filter(previous_version_id__in=frontier)
                           .exclude(pk__in=tree).values_list('pk', flat=True))
            tree |= children
            frontier = list(children)
        in_force = model.all_tenants.filter(pk__in=tree)
        if any(f.name == 'is_temporary' for f in model._meta.get_fields()):
            in_force = in_force.filter(is_temporary=False)
        rule = getattr(model, 'VERSION_IN_FORCE', None)
        if rule is not None:
            in_force = in_force.filter(rule)
            # Prefer the current one; a line never flipped falls back to the latest.
            in_force = in_force.filter(is_current_version=True) or in_force
        else:
            in_force = in_force.filter(is_current_version=True)
        head = max(in_force, key=lambda v: v.version or 0, default=None)
        if head is None:
            return parents(self)
        line = parents(head)
        if self.pk in {v.pk for v in line}:
            return line
        return parents(self)

    def get_version(self, version_number):
        """Get a specific version number"""
        versions = self.get_version_history()
        for v in versions:
            if v.version == version_number:
                return v
        return None

    def get_current_version(self):
        """Get the current (latest) version"""
        versions = self.get_version_history()
        return versions[-1] if versions else None

    def __str__(self):
        base_str = super().__str__() if hasattr(super(), '__str__') else str(self.pk)
        return f"{base_str} (v{self.version})"


# Utility functions and enums

def part_doc_upload_path(self, filename):
    """
    Constructs a secure, tenant-isolated file upload path.

    The final path structure is:
        parts_docs/{tenant_slug}/{YYYY-MM-DD}/{uuid}/{file_name}.{ext}

    - tenant_slug: isolates files per tenant (uses 'default' if tenant not set)
    - date: enables time-based organization and backups
    - uuid: prevents path enumeration and filename collisions
    - original filename preserved for user clarity

    Args:
        filename (str): The original name of the uploaded file.

    Returns:
        str: A structured path to store the uploaded file.
    """
    import uuid

    tenant_slug = self.tenant.slug if self.tenant else 'default'
    today = date.today().isoformat()
    unique_id = uuid.uuid4().hex[:12]
    ext = filename.split('.')[-1]

    # Check if file_name already has an extension to avoid double extensions
    file_name = self.file_name
    if file_name.endswith(f'.{ext}'):
        new_filename = file_name
    else:
        new_filename = f"{file_name}.{ext}"

    return os.path.join("parts_docs", tenant_slug, today, unique_id, new_filename)


class ClassificationLevel(models.TextChoices):
    PUBLIC = "PUBLIC", "Public"
    INTERNAL = "INTERNAL", "Internal Use"
    CONFIDENTIAL = "CONFIDENTIAL", "Confidential"
    RESTRICTED = "RESTRICTED", "Restricted"  # serious impact
    SECRET = "SECRET", "Secret"  # critical impact


# Defined here rather than on `Core` (models/reman.py) because BOTH need it and reman
# imports core, not the other way round. One definition, so the customer's standing
# arrangement and the core's actual mode can never offer different options.
FULFILMENT_MODE_CHOICES = [
    ('EXCHANGE', 'Exchange — customer gets a unit from stock'),
    ('REPAIR_RETURN', 'Repair & return — this unit goes back to them'),
]


class Companies(SecureModel):
    """
    Represents a company or customer entity associated with deals, parts, and HubSpot CRM integration.

    Stores identifying information and external CRM reference data.
    """

    _is_versioned = True  # engineering judgment — supplier qualification

    documents = GenericRelation('Tracker.Documents')
    """Documents attached to this company (agreements, NDAs, certifications, approved vendor docs, etc.)"""

    name = models.CharField(max_length=50)
    """The display name of the company or customer."""

    # Optional (user ruling 2026-12-03): a company is often just its name.
    description = models.TextField(blank=True, default="")
    """A longer text description providing context or background on the company."""

    hubspot_api_id = models.CharField(max_length=50, null=True, blank=True)
    """The unique identifier for this company in the HubSpot API (used for CRM integration)."""

    default_outside_process_turnaround_days = models.PositiveIntegerField(
        null=True, blank=True,
        help_text=(
            "Default subcontract turnaround (calendar days) when this company is a step's "
            "outside-process vendor and the step doesn't specify its own lead time. Used by "
            "the scheduler to reserve elapsed vendor time for outside-process operations."
        ),
    )
    """Supplier-level default outside-process turnaround (calendar days); see Steps.outside_process_lead_days."""

    default_core_fulfilment_mode = models.CharField(
        max_length=20, choices=FULFILMENT_MODE_CHOICES, null=True, blank=True,
        help_text=(
            "This customer's standing arrangement for cores they send in: do they get "
            "their own unit back, or one from stock? An exchange programme is a "
            "contract, not a per-unit decision, so receiving inherits it rather than "
            "asking a clerk to guess. Blank means nobody has recorded an arrangement — "
            "distinct from 'exchange', because the receipt screen can then say so and "
            "prompt for it instead of implying a decision that was never made."
        ),
    )
    """Default for `Core.fulfilment_mode` at receipt.

    Nullable ON PURPOSE. The cost of being wrong here is asymmetric: treating a
    repair-and-return unit as an exchange means its components go into the harvest pool
    and the customer's own unit can no longer be reassembled, while the reverse just
    adds ceremony. So "unknown" has to be representable, and visibly so, rather than
    silently collapsing into the cheaper-looking option."""

    # What the company is to us; a company can be both (a customer who also supplies
    # cores). Pickers ask for suppliers or customers, not "companies". Whoever creates a
    # company chooses (user ruling 2026-12-03): the form starts unticked, the API refuses
    # neither (CompanySerializer.validate), and the import, workbook, seed and bootstrap
    # paths set both explicitly. The column default is kept only for rows made in code;
    # no product path relies on it.
    is_customer = models.BooleanField(default=True, help_text="Buys from us.")
    is_supplier = models.BooleanField(default=True, help_text="Sells to us.")
    address = models.TextField(
        blank=True, help_text="Postal address — printed on SCARs and return-to-vendor sheets.")
    # Some customers want a Certificate of Conformance with every shipment; most don't.
    requires_coc_on_shipment = models.BooleanField(
        default=False, help_text="Print a Certificate of Conformance with every shipment to this customer.")

    class Meta:
        verbose_name_plural = 'Companies'
        verbose_name = 'Company'

    def __str__(self):
        """Returns the company name for display in admin and string contexts."""
        return self.name


class ExternalAPIOrderIdentifier(SecureModel):
    """
    Maps external API pipeline stage IDs to human-readable names.

    Originally designed for HubSpot but kept generic for future integrations.
    When HubSpot API returns cryptic stage IDs (e.g., '123456789'),
    this model provides the human-readable name (e.g., 'Qualification').
    Supports tracking which pipeline each stage belongs to and stage ordering.

    Note: While named generically, this is currently HubSpot-specific.
    For other integrations, consider creating SalesforceStage, NetSuiteStage, etc.
    """

    stage_name = models.CharField(max_length=100)
    """Human-readable stage name (e.g., 'Qualification', 'Closed Won')."""

    API_id = models.CharField(max_length=50)
    """The external system's identifier for the stage (e.g., from HubSpot API)."""

    pipeline_id = models.CharField(max_length=50, null=True, blank=True)
    """Pipeline ID this stage belongs to (e.g., HubSpot pipeline ID)."""

    display_order = models.IntegerField(default=0)
    """Order in which this stage appears in the pipeline (for progress tracking)."""

    last_synced_at = models.DateTimeField(null=True, blank=True)
    """When this stage was last synced from the external system."""

    include_in_progress = models.BooleanField(default=False)
    """Whether to include this gate in customer progress tracking. Set to True for active pipeline gates."""

    class Meta:
        verbose_name = "External API Order Identifier"
        verbose_name_plural = "External API Order Identifiers"
        ordering = ['pipeline_id', 'display_order']
        indexes = [
            models.Index(fields=['pipeline_id', 'display_order']),
            models.Index(fields=['API_id']),
        ]
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'stage_name'], name='externalapiorderid_tenant_stage_uniq'),
        ]

    def __str__(self):
        """Returns a string that clearly represents the stage."""
        return self.stage_name

    def get_customer_display_name(self):
        """
        Get customer-facing display name by removing 'Gate [Number]' prefix.

        Examples:
            'Gate One Quotation' -> 'Quotation'
            'Gate Two Design Review' -> 'Design Review'
            'Gate Five' -> 'Gate Five'
            'Closed Won' -> 'Closed Won'
        """
        import re
        # Remove "Gate [Word] " prefix if present
        cleaned = re.sub(r'^Gate\s+\w+\s+', '', self.stage_name)
        # If nothing was removed or result is empty, return original
        return cleaned if cleaned and cleaned != self.stage_name else self.stage_name


class ArchiveReason(SecureModel):
    """
    Represents the reason and metadata for archiving a model instance.

    This model supports generic relationships to any other model in the system
    and is used to log why and by whom an object was archived. Useful for auditing,
    compliance, and traceability in regulated environments.
    """

    REASON_CHOICES = [("completed", "Completed"), ("user_error", "Archived due to User Error"),
                      ("obsolete", "Obsolete"), ]
    """Standardized choices explaining why the object was archived."""

    reason = models.CharField(max_length=50, choices=REASON_CHOICES)
    """The reason for archiving the object (e.g., completed, error, obsolete)."""

    notes = models.TextField(blank=True)
    """Optional free-text notes describing the archive context."""

    content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT)
    """The content type of the related object (generic foreign key base)."""

    object_id = models.CharField(max_length=36)
    """The ID of the related object being archived (CharField for UUID compatibility)."""

    content_object = GenericForeignKey("content_type", "object_id")
    """The actual model instance being archived (resolved via generic relation)."""

    archived_at = models.DateTimeField(auto_now_add=True)
    """Timestamp when the object was archived."""

    user = models.ForeignKey('User', on_delete=models.SET_NULL, null=True, blank=True)
    """Optional user responsible for the archive action."""

    class Meta:
        verbose_name = 'Archive Reason'
        verbose_name_plural = 'Archive Reasons'
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'content_type', 'object_id'],
                condition=models.Q(deleted_at__isnull=True),
                name='archivereason_tenant_content_object_unique'
            ),
        ]

    def __str__(self):
        """
        Returns a human-readable string summarizing the archive entry.
        """
        return f"{self.content_object} → {self.reason}"


class User(AbstractUser):
    """
    Extends Django's built-in AbstractUser to associate users with a tenant and company.

    User does NOT inherit SecureModel, so tenant FK is added directly here.
    Includes a timestamp for user registration and optional organizational linkage for access scoping.
    """

    # Tenant scoping - User belongs to a tenant (SaaS customer)
    tenant = models.ForeignKey(
        'Tenant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='users',
        help_text="Tenant this user belongs to"
    )

    class UserType(models.TextChoices):
        INTERNAL = 'INTERNAL', 'Internal'  # Staff user of the tenant
        PORTAL = 'PORTAL', 'Portal'  # External customer portal user

    user_type = models.CharField(
        max_length=20,
        choices=UserType.choices,
        default=UserType.INTERNAL,
        help_text="Type of user account"
    )

    job_role = models.ForeignKey(
        'Tracker.JobRole',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='users',
        help_text="Primary job role / position - drives the required-competency profile.",
    )

    default_shift = models.ForeignKey(
        'Tracker.Shift',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='rostered_operators',
        help_text="The shift this operator is rostered to. Layer-2 dispatch only "
                  "assigns work during this shift's windows; an operator with no "
                  "shift is not dispatchable.",
    )

    first_name = models.CharField(max_length=150, blank=True, null=True)
    """User's first name - nullable to support HubSpot contacts without complete information."""

    last_name = models.CharField(max_length=150, blank=True, null=True)
    """User's last name - nullable to support HubSpot contacts without complete information."""

    date_joined = models.DateTimeField(default=timezone.now)
    """Timestamp for when the user account was created."""

    parent_company = models.ForeignKey(Companies, on_delete=models.SET_NULL, null=True, blank=True, default=None,
                                       related_name='users')
    """
    Optional reference to the company this user belongs to.

    For internal users: their employer (the tenant's company record).
    For portal users: the customer company they represent.
    Must belong to the same tenant as the user.
    """

    # For a contact at a supplier or customer (usually a user who never logs in): what
    # they're the person *for*, so a SCAR goes to quality and a late order is chased
    # with whoever handles deliveries.
    CONTACT_ROLE_CHOICES = [
        ('QUALITY', 'Quality'),
        ('EXPEDITING', 'Deliveries / expediting'),
        ('GENERAL', 'General'),
    ]
    contact_role = models.CharField(
        max_length=12, choices=CONTACT_ROLE_CHOICES, blank=True,
        help_text="For an outside contact: what to come to them about.")

    # =========================================================================
    # ITAR / Export Control Fields
    # =========================================================================
    citizenship = models.CharField(
        max_length=3,
        blank=True,
        help_text="ISO 3166-1 alpha-3 country code (e.g., USA, GBR, DEU)"
    )
    """User's country of citizenship for export control determination."""

    # Per-regime authorization flags (auditable booleans for compliance queries)
    us_person = models.BooleanField(
        default=False,
        help_text="ITAR 'US Person': US citizen, permanent resident, or protected individual (22 CFR 120.62)"
    )
    """Authorized to access ITAR-controlled technical data and EAR-controlled items."""

    eu_authorized = models.BooleanField(
        default=False,
        help_text="EU Person: Authorized under EU Dual-Use Regulation (EC 428/2009)"
    )
    """Authorized to access EU dual-use controlled items."""

    uk_authorized = models.BooleanField(
        default=False,
        help_text="UK Person: Authorized under UK Export Control Act 2002 / ECJU"
    )
    """Authorized to access UK export-controlled items."""

    export_control_verified = models.BooleanField(
        default=False,
        help_text="Whether export control status has been verified by authorized personnel"
    )
    """Indicates HR/security has verified the user's export control eligibility."""

    export_control_verified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When export control status was last verified"
    )
    """Timestamp of last export control verification."""

    export_control_verified_by = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='export_verifications_performed',
        help_text="User who verified export control status"
    )
    """The authorized user who performed export control verification."""

    export_control_notes = models.TextField(
        blank=True,
        help_text="Notes on special authorizations (TAAs, specific licenses, Canadian exemption, etc.)"
    )
    """For documenting TAAs, license exceptions, AUKUS/Canada exemptions, etc."""

    class Meta:
        verbose_name_plural = 'Users'
        verbose_name = 'User'

    def get_full_name(self):
        """First + last name, or '' when neither is set.

        Overrides `AbstractUser.get_full_name`, which builds the name with
        `"%s %s" % (self.first_name, self.last_name)`. This model declares
        both fields `null=True` (Django's own are `blank=True` non-null), so
        the parent renders the literal string ``"None None"`` for a user
        with no name set — and because that is truthy, the
        ``get_full_name() or username`` idiom used across ~50 call sites
        never reaches its fallback.

        That surfaced as "None None" wherever a person is named: the
        customer- and auditor-facing report PDFs (SCAR, NCR, CAPA report,
        calibration certificate, deviation request, training record, SPC)
        all do ``full.strip() or email or username`` and were defeated the
        same way, as were approval notification emails and several
        ``__str__`` methods.

        Fixing the accessor rather than the call sites keeps the standard
        idiom correct everywhere instead of patching each caller.
        """
        parts = [part for part in (self.first_name, self.last_name) if part]
        return ' '.join(parts).strip()

    def get_short_name(self):
        """First name, or '' when unset — `AbstractUser` returns the raw
        field, which is None here rather than ''."""
        return self.first_name or ''

    @property
    def display_name(self):
        """Return full name with username fallback for display purposes."""
        full_name = self.get_full_name()
        return full_name if full_name else self.username

    def save(self, *args, **kwargs):
        # Validate parent_company belongs to same tenant
        if self.parent_company_id and self.tenant_id:
            # Avoid circular import by checking via FK
            if hasattr(self.parent_company, 'tenant_id') and self.parent_company.tenant_id != self.tenant_id:
                raise ValueError("User's parent_company must belong to the same tenant")
        # One person, one identifier: the username is always the account's email (filled
        # here, never edited separately), so no account can carry another person's
        # address as its name. An account with no email keeps the username it has.
        if self.email and self.username != self.email:
            self.username = self.email
            update_fields = kwargs.get('update_fields')
            if update_fields is not None and 'username' not in update_fields:
                kwargs['update_fields'] = list(update_fields) + ['username']
        super().save(*args, **kwargs)

    def deactivate(self, reason=""):
        """Thin wrapper — delegates to `services.core.user.deactivate_user`."""
        from Tracker.services.core.user import deactivate_user
        return deactivate_user(self)

    def reactivate(self):
        """Thin wrapper — delegates to `services.core.user.reactivate_user`."""
        from Tracker.services.core.user import reactivate_user
        return reactivate_user(self)

    # =========================================================================
    # Tenant-Scoped Group Methods
    # =========================================================================

    # With no tenant this is the HOME tenant, not the request's. Outside a request, pass
    # the tenant (or enter tenant_context and set _current_tenant, as needs_you does);
    # the approval-stage lookups that call it bare stay as they are (ruling 2026-12-01).
    def get_tenant_groups(self, tenant=None):
        """
        Get all TenantGroups the user belongs to in the specified tenant.

        Args:
            tenant: Tenant instance. Defaults to self.tenant if not specified.

        Returns:
            QuerySet of TenantGroup objects
        """
        from Tracker.models import TenantGroup  # Late import to avoid circular reference
        tenant = tenant or self.tenant
        if not tenant:
            return TenantGroup.objects.none()
        return TenantGroup.objects.filter(
            role_assignments__user=self,
            tenant=tenant,
        ).distinct()

    def get_tenant_group_names(self, tenant=None):
        """
        Get set of group names for the user in the specified tenant.

        Useful for caching and permission checks.

        Args:
            tenant: Tenant instance. Defaults to self.tenant if not specified.

        Returns:
            Set of group name strings
        """
        from Tracker.models import UserRole  # Late import to avoid circular reference
        tenant = self._resolve_tenant(tenant)
        if not tenant:
            return set()
        return set(
            UserRole.objects.filter(
                user=self,
                group__tenant=tenant
            ).values_list('group__name', flat=True)
        )

    def has_tenant_group(self, group_name, tenant=None):
        """
        Check if user has a specific group membership in the tenant.

        Args:
            group_name: Name of the group to check
            tenant: Tenant instance. Defaults to self.tenant if not specified.

        Returns:
            Boolean indicating membership
        """
        from Tracker.models import UserRole  # Late import to avoid circular reference
        tenant = self._resolve_tenant(tenant)
        if not tenant:
            return False
        return UserRole.objects.filter(
            user=self,
            group__name=group_name,
            group__tenant=tenant
        ).exists()

    def add_to_tenant_group(self, group_or_name, tenant=None, granted_by=None):
        """Thin wrapper — delegates to `services.core.user.add_user_to_tenant_group`."""
        from Tracker.services.core.user import add_user_to_tenant_group
        return add_user_to_tenant_group(self, group_or_name, tenant=tenant, granted_by=granted_by)

    def remove_from_tenant_group(self, group_or_name, tenant=None):
        """Thin wrapper — delegates to `services.core.user.remove_user_from_tenant_group`."""
        from Tracker.services.core.user import remove_user_from_tenant_group
        return remove_user_from_tenant_group(self, group_or_name, tenant=tenant)

    # =========================================================================
    # Convenience Methods (using Groups constants)
    # =========================================================================

    def grant_group(self, group_name, tenant=None, granted_by=None):
        """Thin wrapper — delegates to `services.core.user.grant_group_to_user`."""
        from Tracker.services.core.user import grant_group_to_user
        return grant_group_to_user(self, group_name, tenant=tenant, granted_by=granted_by)

    def revoke_group(self, group_name, tenant=None):
        """Thin wrapper — delegates to `services.core.user.revoke_group_from_user`."""
        from Tracker.services.core.user import revoke_group_from_user
        return revoke_group_from_user(self, group_name, tenant)

    def has_group(self, group_names, tenant=None):
        """
        Check if user has any of the specified TenantGroups in a tenant.

        Supports checking a single group or multiple groups at once.

        Args:
            group_names: Single group name string, or set/list of group names
            tenant: Tenant instance. Defaults to user's resolved tenant if not specified.

        Returns:
            Boolean indicating membership in any of the specified groups

        Example:
            from Tracker.groups import Groups

            # Single group
            user.has_group(Groups.PRODUCTION_OPERATOR)

            # Multiple groups (returns True if user has ANY of them)
            user.has_group(Groups.INTERNAL_STAFF)  # INTERNAL_STAFF is a set
        """
        from Tracker.models import UserRole

        tenant = self._resolve_tenant(tenant)
        if not tenant:
            return False

        # Normalize to set
        if isinstance(group_names, str):
            group_names = {group_names}
        elif not isinstance(group_names, set):
            group_names = set(group_names)

        return UserRole.objects.filter(
            user=self,
            group__tenant=tenant,
            group__name__in=group_names
        ).exists()

    def is_internal_staff(self, tenant=None):
        """
        Check if user has any internal staff group in the tenant.

        Internal staff groups: Admin, QA_Manager, QA_Inspector,
        Production_Manager, Production_Operator, Document_Controller

        Args:
            tenant: Tenant instance. Defaults to self.tenant if not specified.

        Returns:
            Boolean
        """
        from Tracker.groups import Groups
        return self.has_group(Groups.INTERNAL_STAFF, tenant)

    def is_customer(self, tenant=None):
        """
        Check if user is a customer (external) in the tenant.

        Args:
            tenant: Tenant instance. Defaults to self.tenant if not specified.

        Returns:
            Boolean
        """
        from Tracker.groups import Groups
        return self.has_group(Groups.CUSTOMER, tenant)

    # =========================================================================
    # SIMPLE ROLE-BASED ACCESS
    # =========================================================================

    def get_user_roles(self, tenant=None):
        """Get all UserRole assignments for this user in a tenant."""
        tenant = tenant or self.tenant
        if not tenant:
            return UserRole.objects.none()

        return UserRole.objects.filter(
            user=self,
            group__tenant=tenant
        ).select_related('group', 'facility', 'company')

    def has_any_role(self, tenant=None):
        """Check if user has any role in a tenant."""
        tenant = tenant or self.tenant
        if not tenant:
            return False
        return self.get_user_roles(tenant).exists()


    # -------------------------------------------------------------------------
    # Permission checking methods (action permissions via TenantGroup.permissions)
    # -------------------------------------------------------------------------

    def get_tenant_permissions(self, tenant=None):
        """
        Get all permission codenames for user in tenant (cached).

        Returns a set of permission codenames like {'add_orders', 'view_parts', ...}
        """
        from django.core.cache import cache
        from django.contrib.auth.models import Permission

        tenant = self._resolve_tenant(tenant)
        if not tenant:
            return set()

        cache_key = f'user_{self.id}_tenant_{tenant.id}_perms'
        perms = cache.get(cache_key)

        if perms is None:
            if self.is_superuser:
                # Superuser has all permissions
                perms = set(Permission.objects.values_list('codename', flat=True))
            else:
                # Get permissions from all groups user belongs to in this tenant
                perms = set(Permission.objects.filter(
                    tenant_groups__role_assignments__user=self,
                    tenant_groups__tenant=tenant
                ).values_list('codename', flat=True))

            cache.set(cache_key, perms, timeout=300)  # 5 min cache

        return perms

    def _resolve_tenant(self, tenant=None):
        """
        Resolve which tenant to use for permission checks.

        Resolution order:
        1. Explicit tenant parameter (for programmatic checks)
        2. _current_tenant (set by TenantMiddleware for current request)
        3. self.tenant (user's home tenant)

        This enables both:
        - Dedicated mode: middleware sets default tenant on every request
        - SaaS mode: middleware resolves tenant from header/subdomain

        An API request that resolved no tenant (`_tenant_from_request`, set by the
        tenant-membership authentication) resolves to none: the home tenant is only the
        default outside a request, never a request's fallback.
        """
        if tenant:
            return tenant
        if hasattr(self, '_current_tenant') and self._current_tenant:
            return self._current_tenant
        if getattr(self, '_tenant_from_request', False):
            return None
        return self.tenant

    def has_tenant_perm(self, perm, tenant=None):
        """
        Check if user has specific permission in tenant.

        Args:
            perm: Permission codename (e.g., 'add_orders', 'approve_disposition')
            tenant: Tenant to check. Auto-resolves if not provided:
                    1. Current request's tenant (from middleware)
                    2. User's home tenant

        Returns:
            bool: True if user has the permission
        """
        if self.is_superuser:
            return True

        # Staff get read-only access to any tenant (for support)
        if self.is_staff and perm.startswith('view_'):
            return True

        tenant = self._resolve_tenant(tenant)
        if not tenant:
            return False

        return perm in self.get_tenant_permissions(tenant)

    def has_tenant_perms(self, perms, tenant=None):
        """
        Check if user has all specified permissions.

        Args:
            perms: Iterable of permission codenames
            tenant: Tenant to check. Auto-resolves if not provided.

        Returns:
            bool: True if user has ALL the permissions
        """
        if self.is_superuser:
            return True

        tenant = self._resolve_tenant(tenant)
        if not tenant:
            return False

        user_perms = self.get_tenant_permissions(tenant)
        return all(perm in user_perms for perm in perms)

    def clear_permission_cache(self, tenant=None):
        """Thin wrapper — delegates to `services.core.user.clear_user_permission_cache`."""
        from Tracker.services.core.user import clear_user_permission_cache
        return clear_user_permission_cache(self, tenant)

    @classmethod
    def create_tenant_user(cls, username, tenant, group=None, email=None, password=None, **kwargs):
        """
        Create a user with tenant and optional group in one call.

        Convenience factory method for tests and user provisioning.

        Args:
            username: Username for the new user
            tenant: Tenant instance to assign
            group: Optional group name to add user to (e.g., Groups.PRODUCTION_OPERATOR)
            email: Optional email (defaults to username@example.com)
            password: Optional password (defaults to 'testpass')
            **kwargs: Additional fields (us_person, first_name, etc.)

        Returns:
            User instance

        Example:
            from Tracker.groups import Groups

            user = User.create_tenant_user(
                'operator1',
                tenant=acme,
                group=Groups.PRODUCTION_OPERATOR,
                us_person=True
            )
        """
        email = email or f"{username}@example.com"
        password = password or 'testpass'

        user = cls.objects.create_user(
            username=username,
            email=email,
            password=password,
            tenant=tenant,
            **kwargs
        )

        if group:
            user.grant_group(group, tenant)

        return user

    def __str__(self):
        """Username, plus the full name when there is one.

        Interpolating `first_name`/`last_name` directly rendered the literal
        "gate_op: None None" for a nameless user, because both fields are
        `null=True` here. The `get_full_name()` override above fixes every
        caller that goes *through* the accessor, but this method bypassed it
        — so `str(user)` kept leaking "None None" into admin dropdowns, log
        lines and assertion messages.
        """
        full = self.get_full_name()
        return f"{self.username}: {full}" if full else self.username


class UserInvitation(models.Model):
    """
    Tracks invitation tokens for user account activation.

    Allows staff to invite customers to create accounts with secure, time-limited tokens.
    Maintains history of invitations sent, accepted, and expired.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='invitations')
    """The user being invited."""

    token = models.CharField(max_length=64, unique=True, db_index=True)
    """Secure random token for invitation link."""

    invited_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='invitations_sent')
    """Staff member who sent the invitation."""

    sent_at = models.DateTimeField(auto_now_add=True)
    """Timestamp when invitation was sent."""

    expires_at = models.DateTimeField()
    """Expiration timestamp for the invitation token."""

    accepted_at = models.DateTimeField(null=True, blank=True)
    """Timestamp when user accepted invitation and completed signup."""

    accepted_ip_address = models.GenericIPAddressField(null=True, blank=True)
    """IP address from which the invitation was accepted."""

    accepted_user_agent = models.TextField(null=True, blank=True)
    """User agent string from the browser used to accept invitation."""

    class Meta:
        verbose_name = 'User Invitation'
        verbose_name_plural = 'User Invitations'
        ordering = ['-sent_at']
        indexes = [
            models.Index(fields=['token']),
            models.Index(fields=['user', '-sent_at']),
        ]

    def __str__(self):
        status = "accepted" if self.accepted_at else ("expired" if self.is_expired() else "pending")
        return f"Invitation for {self.user.email} ({status})"

    def is_expired(self):
        """Check if invitation has expired."""
        return timezone.now() > self.expires_at and not self.accepted_at

    def is_valid(self):
        """Check if invitation is still valid (not expired and not yet accepted)."""
        return not self.accepted_at and not self.is_expired()

    @classmethod
    def generate_token(cls):
        """Generate a secure random token."""
        import secrets
        return secrets.token_urlsafe(48)


class PasswordResetLink(models.Model):
    """A password reset link an administrator issued to hand over in person
    (services/core/sign_in). Its own lifetime, chosen when it was issued — the token
    carries only the global ceiling — and when it was used. The token itself isn't
    kept, only its hash."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reset_links')
    issued_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='reset_links_issued')
    token_hash = models.CharField(max_length=64, unique=True)
    issued_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-issued_at']

    def __str__(self):
        return f"Reset link for {self.user.email} ({'used' if self.used_at else 'unused'})"


class NotificationTask(SecureModel):
    """
    Unified notification task supporting both recurring (fixed interval)
    and escalating (deadline-based) notifications.

    Sends by email (channel_type). In-app delivery is NotificationOutbox's.

    Examples:
    - Weekly order reports: interval_type='FIXED', day_of_week=4, time='15:00', interval_weeks=1
    - CAPA reminders: interval_type='DEADLINE_BASED', deadline=due_date, escalation_tiers=[...]

    Tenant-scoped: every notification belongs to a tenant (resolved from
    the recipient's tenant at creation time via ContextVar auto-inject).
    """

    # Keep the existing integer primary key — overriding SecureModel's
    # UUIDField default. Converting to UUID would invalidate the existing
    # notification_task table without any benefit (no external FKs).
    id = models.BigAutoField(primary_key=True)

    # Notification types. Event-driven types (STEP_FAILURE, etc.) are
    # added here and must match a key in
    # Tracker.notifications.handlers.NOTIFICATION_HANDLERS plus an entry
    # in NotificationRule's NotificationEventType if they are fired via
    # the rule-based dispatcher.
    NOTIFICATION_TYPES = [
        ('WEEKLY_REPORT', 'Weekly Order Report'),
        ('CAPA_REMINDER', 'CAPA Reminder'),
        ('APPROVAL_REQUEST', 'Approval Request'),
        ('APPROVAL_DECISION', 'Approval Decision'),
        ('APPROVAL_ESCALATION', 'Approval Escalation'),
        ('STEP_FAILURE', 'Part failed at step'),
    ]

    # Interval types
    INTERVAL_TYPES = [
        ('FIXED', 'Fixed Interval'),
        ('DEADLINE_BASED', 'Deadline Based'),
    ]

    # Notification status
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('SENT', 'Sent'),
        ('FAILED', 'Failed'),
        ('CANCELLED', 'Cancelled'),
        # Due but not sent: the deployment sends no email (EMAIL_ENABLED off). Not a
        # delivery; never rescheduled or retried.
        ('SKIPPED', 'Skipped'),
    ]

    # Email only. Every creator sets EMAIL; in-app delivery is the rules/outbox system's
    # (NotificationOutbox, channel 'in_app'), not this model's.
    CHANNEL_TYPES = [
        ('EMAIL', 'Email'),
    ]

    # Core fields
    notification_type = models.CharField(max_length=50, choices=NOTIFICATION_TYPES)
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notification_tasks')
    channel_type = models.CharField(max_length=20, choices=CHANNEL_TYPES, default='EMAIL')
    interval_type = models.CharField(max_length=20, choices=INTERVAL_TYPES)

    # Fixed interval fields (for recurring notifications)
    day_of_week = models.IntegerField(null=True, blank=True, help_text="0=Monday, 6=Sunday")
    time = models.TimeField(null=True, blank=True,
                            help_text="Time of day on the plant's clock (the tenant's timezone)")
    interval_weeks = models.IntegerField(null=True, blank=True, help_text="Number of weeks between sends")

    # Deadline-based fields (for escalating notifications)
    deadline = models.DateTimeField(null=True, blank=True, help_text="Deadline for escalation calculation")
    escalation_tiers = models.JSONField(
        null=True,
        blank=True,
        help_text="List of [threshold_days, interval_days] tuples. Example: [[28, 28], [14, 7], [0, 3.5], [-999, 1]]"
    )

    # State tracking
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING')
    attempt_count = models.IntegerField(default=0)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    next_send_at = models.DateTimeField(db_index=True, help_text="When this notification should be sent (UTC)")
    max_attempts = models.IntegerField(null=True, blank=True, help_text="Max sends before stopping. Null = infinite")

    # Related object (optional, for context)
    related_content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, null=True, blank=True)
    related_object_id = models.CharField(max_length=36, null=True, blank=True)
    related_object = GenericForeignKey('related_content_type', 'related_object_id')

    # Set for tasks produced by the rule-based dispatcher
    # (`services.core.notification.notify`). Provides provenance and the
    # key for per-(rule, recipient) cooldown lookups. Null for legacy
    # tasks created by approval / weekly-report / CAPA flows.
    # Forward reference because NotificationRule lives in
    # Tracker.models.notifications, which imports from this module.
    source_rule = models.ForeignKey(
        'Tracker.NotificationRule',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='notification_tasks',
    )

    # created_at / updated_at inherited from SecureModel.

    class Meta:
        verbose_name = 'Notification Task'
        verbose_name_plural = 'Notification Tasks'
        indexes = [
            models.Index(fields=['recipient', 'notification_type', 'channel_type']),
            models.Index(fields=['status', 'next_send_at']),
            models.Index(fields=['related_content_type', 'related_object_id']),
            # Explicit because NotificationTask.Meta overrides SecureModel.Meta.indexes.
            models.Index(fields=['tenant', 'created_at']),
        ]
        ordering = ['next_send_at']

    def __str__(self):
        return f"{self.get_notification_type_display()} to {self.recipient.email} via {self.channel_type}"

    def calculate_next_send(self):
        """Thin wrapper — delegates to `services.core.notification.calculate_next_send`."""
        from Tracker.services.core.notification import calculate_next_send
        return calculate_next_send(self)

    def _get_current_interval(self):
        """Get the interval (in days) until next send based on escalation tier."""
        if self.interval_type == 'FIXED':
            return self.interval_weeks * 7

        elif self.interval_type == 'DEADLINE_BASED':
            tier = self._find_matching_tier()
            return tier[1] if tier else 1  # Default to 1 day if no tier found

        else:
            raise ValueError(f"Unknown interval_type: {self.interval_type}")

    def _find_matching_tier(self):
        """Find the matching escalation tier based on days until deadline."""
        if self.interval_type != 'DEADLINE_BASED' or not self.escalation_tiers or not self.deadline:
            return None

        # Whole plant days to the deadline — the reading the sweep uses
        # (tasks.capa_reminder_interval): a timedelta's days floored a morning send to one
        # day fewer (15 days out read 14; overdue a day early).
        from Tracker.services.core.clock import plant_date
        base_time = self.last_sent_at or self.created_at
        days_until = (plant_date(self.deadline, self.tenant_id)
                      - plant_date(base_time, self.tenant_id)).days

        # Find first matching tier
        for tier in self.escalation_tiers:
            if days_until > tier[0]:
                return tier

        # Fallback to last tier
        return self.escalation_tiers[-1] if self.escalation_tiers else None

    def should_send(self):
        """Thin wrapper — delegates to `services.core.notification.should_send_notification`."""
        from Tracker.services.core.notification import should_send_notification
        return should_send_notification(self)

    def mark_sent(self, success=True, sent_at=None):
        """Thin wrapper — delegates to `services.core.notification.mark_notification_sent`."""
        from Tracker.services.core.notification import mark_notification_sent
        return mark_notification_sent(self, success=success, sent_at=sent_at)


class Approval_Type(models.TextChoices):
    DOCUMENT_RELEASE = 'DOCUMENT_RELEASE', 'Document Release'
    CAPA_APPROVAL = 'CAPA_APPROVAL', 'CAPA Approval'
    CAPA_CRITICAL = 'CAPA_CRITICAL', 'CAPA Critical'
    CAPA_MAJOR = 'CAPA_MAJOR', 'CAPA Major'
    ECO = 'ECO', 'Engineering Change Order'
    TRAINING_CERT = 'TRAINING_CERT', 'Training Certification'
    PROCESS_APPROVAL = 'PROCESS_APPROVAL', 'Process Approval'

    # Change Control (Phase 1: process changes)
    PCR_APPROVAL = 'PCR_APPROVAL', 'Process Change Request Approval'
    PCO_APPROVAL = 'PCO_APPROVAL', 'Process Change Order Approval'
    PCN_RELEASE = 'PCN_RELEASE', 'Process Change Notice Release'

    # Part approval (production qualification of a part/supplier pair)
    PPAP = 'PPAP', 'PPAP'
    FAI = 'FAI', 'First Article (FAI / AS9102)'

    # Accepting a receiving lot whose sample isn't finished (user decision 2026-11-10)
    RECEIVING_ACCEPT_INCOMPLETE = 'RECEIVING_ACCEPT_INCOMPLETE', 'Accept lot on an unfinished sample'

    # Raising one item's life limit — a tool, a part, a core (user ruling 2026-11-11):
    # someone other than the requester approves it.
    LIFE_LIMIT_EXTENSION = 'LIFE_LIMIT_EXTENSION', 'Life limit extension'

class Approval_Status_Type(models.TextChoices):
    NOT_REQUIRED = 'NOT_REQUIRED', 'Not Required'
    PENDING = 'PENDING', 'Pending'
    APPROVED = 'APPROVED', 'Approved'
    REJECTED = 'REJECTED', 'Rejected'
    CANCELLED = 'CANCELLED', 'Cancelled'

class ApprovalFlows(models.TextChoices):
    ALL_REQUIRED = 'ALL_REQUIRED', 'All Required'
    THRESHOLD = 'THRESHOLD', 'Threshold'
    ANY = 'ANY', 'Any'

class SequenceTypes(models.TextChoices):
    PARALLEL = 'PARALLEL', 'Parallel'
    SEQUENTIAL = 'SEQUENTIAL', 'Sequential'

class ApprovalDelegation(models.TextChoices):
    OPTIONAL = 'OPTIONAL', 'Optional'
    DISABLED = 'DISABLED', 'Disabled'


class ApproverAssignmentSource(models.TextChoices):
    """How an approver was assigned to an approval request"""
    TEMPLATE_DEFAULT = 'TEMPLATE_DEFAULT', 'Template Default'
    TEMPLATE_GROUP = 'TEMPLATE_GROUP', 'Template Group Auto-Assign'
    MANUAL = 'MANUAL', 'Manual Assignment'
    DELEGATION = 'DELEGATION', 'Delegated'
    ESCALATION = 'ESCALATION', 'Escalation'
    CLAIMED = 'CLAIMED', 'Claimed from Group'


class ApproverAssignment(models.Model):
    """
    Through model for ApprovalRequest approvers.

    Tracks metadata about how/when each approver was assigned, enabling:
    - Audit trail for approver assignments
    - Sequential approval ordering
    - Tracking auto-assigned vs manual assignments
    - Reminders and escalation targeting
    """
    approval_request = models.ForeignKey(
        'ApprovalRequest',
        on_delete=models.CASCADE,
        related_name='approver_assignments'
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='approval_assignments'
    )

    # Assignment metadata
    is_required = models.BooleanField(
        default=True,
        help_text="True for required approvers, False for optional/FYI"
    )
    sequence_order = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Order in sequential approval flow (null for parallel)"
    )
    assignment_source = models.CharField(
        max_length=20,
        choices=ApproverAssignmentSource.choices,
        default=ApproverAssignmentSource.MANUAL
    )

    # Audit fields
    assigned_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approver_assignments_made',
        help_text="User who made this assignment (null for auto-assignments)"
    )
    assigned_at = models.DateTimeField(auto_now_add=True)

    # For delegations
    delegated_from = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='delegations',
        help_text="Original assignment if this was delegated"
    )
    # The group this seat covers when it was handed on by someone holding it for a
    # group: the delegate isn't a member, but their seat covers the group's stage
    # (approval_stages._unclaimed_groups; user ruling 2026-12-10).
    for_group = models.ForeignKey(
        'TenantGroup', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text="The group this seat covers, when delegated by a member answering for it")
    # A delegated seat covers exactly the groups the delegator's seat covered — several,
    # or none — and never more by the delegate's own membership (change-control round 6,
    # 4a). Group ids; null on a seat that wasn't delegated (for_group is read then).
    covers_groups = models.JSONField(null=True, blank=True)

    # Notification tracking
    notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When approver was notified of this assignment"
    )
    reminder_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of reminder notifications sent"
    )
    last_reminder_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tracker_approver_assignment'
        ordering = ['sequence_order', 'assigned_at']
        constraints = [
            models.UniqueConstraint(
                fields=['approval_request', 'user'],
                name='approverassignment_request_user_uniq'
            ),
        ]
        indexes = [
            models.Index(fields=['approval_request', 'is_required']),
            models.Index(fields=['user', 'assigned_at']),
        ]

    def __str__(self):
        req_str = "Required" if self.is_required else "Optional"
        return f"{self.user.get_full_name()} ({req_str}) - {self.approval_request.approval_number}"


class GroupApproverAssignment(models.Model):
    """
    Through model for ApprovalRequest group assignments.

    When a group is assigned, any member can respond. Tracks assignment metadata.
    """
    approval_request = models.ForeignKey(
        'ApprovalRequest',
        on_delete=models.CASCADE,
        related_name='group_assignments'
    )
    group = models.ForeignKey(
        'TenantGroup',
        on_delete=models.CASCADE,
        related_name='approval_assignments'
    )

    # Assignment metadata
    sequence_order = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Order in sequential approval flow (null for parallel)"
    )
    assignment_source = models.CharField(
        max_length=20,
        choices=ApproverAssignmentSource.choices,
        default=ApproverAssignmentSource.TEMPLATE_GROUP
    )

    # Audit fields
    assigned_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='group_assignments_made'
    )
    assigned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'tracker_group_approver_assignment'
        ordering = ['sequence_order', 'assigned_at']
        constraints = [
            models.UniqueConstraint(
                fields=['approval_request', 'group'],
                name='groupapproverassignment_request_group_uniq'
            ),
        ]

    def __str__(self):
        return f"{self.group.name} - {self.approval_request.approval_number}"


class ApprovalRequest(SecureModel):
    """
    Represents a request for approval on a document, CAPA, or other entity.

    Supports various approval flows including ALL_REQUIRED, THRESHOLD, and ANY.
    Tracks approvers, responses, escalation, and completion status.
    """

    documents = GenericRelation('Tracker.Documents')
    """Supporting documentation submitted with approval requests, sign-off evidence, etc."""

    approval_number = models.CharField(max_length=20)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, null=True, blank=True)
    object_id = models.CharField(max_length=36, null=True, blank=True)
    content_object = GenericForeignKey('content_type', 'object_id')

    approval_type = models.CharField(max_length=50, choices=Approval_Type.choices)
    # The template this request was made from. A type can have several templates (one
    # the default), so the request's own rules — self-approval, say — come from this,
    # not from a lookup by type. Null on requests made before it was recorded, which
    # fall back to the type's default. (User decision 2026-10-29.)
    template = models.ForeignKey('ApprovalTemplate', on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='requests')
    status = models.CharField(max_length=20, choices=Approval_Status_Type.choices, default=Approval_Status_Type.PENDING)

    requested_by = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='approval_requests_made')
    requested_at = models.DateTimeField(auto_now_add=True)

    # Approvers with through model for audit trail and sequencing
    approvers = models.ManyToManyField(
        User,
        through='ApproverAssignment',
        through_fields=('approval_request', 'user'),
        related_name='approval_requests_assigned',
        blank=True
    )
    approver_groups = models.ManyToManyField(
        'TenantGroup',
        through='GroupApproverAssignment',
        related_name='approval_requests_group_assigned',
        blank=True
    )

    flow_type = models.CharField(max_length=20, choices=ApprovalFlows.choices, default=ApprovalFlows.ALL_REQUIRED)
    sequence_type = models.CharField(max_length=20, choices=SequenceTypes.choices, default=SequenceTypes.PARALLEL)
    threshold = models.IntegerField(null=True, blank=True)
    delegation_policy = models.CharField(max_length=20, choices=ApprovalDelegation.choices, default=ApprovalDelegation.DISABLED)
    escalation_day = models.DateField(null=True, blank=True, help_text="Specific date when escalation should trigger")
    escalate_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='escalated_approvals')

    due_date = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    reason = models.TextField(null=True, blank=True)
    notes = models.TextField(null=True, blank=True)

    class Meta:
        ordering = ['-requested_at']
        verbose_name = 'Approval Request'
        verbose_name_plural = 'Approval Requests'
        permissions = [
            ("respond_to_approval", "Can respond to approval requests"),
        ]
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'approval_number'], name='approvalrequest_tenant_number_uniq'),
        ]
        indexes = [
            models.Index(fields=['status', 'due_date'], name='approvalrequest_status_due_idx'),
        ]

    def __str__(self):
        return f"{self.approval_number} - {self.get_approval_type_display()}"

    # =========================================================================
    # BACKWARD-COMPATIBLE APPROVER ACCESSORS
    # =========================================================================
    # These properties provide the same interface as the old ManyToMany fields
    # while using the new through model for proper audit trail.

    @property
    def required_approvers(self):
        """
        Backward-compatible accessor for required approvers.
        Returns a queryset of Users who are required approvers.
        """
        return User.objects.filter(
            approval_assignments__approval_request=self,
            approval_assignments__is_required=True
        )

    @property
    def optional_approvers(self):
        """
        Backward-compatible accessor for optional approvers.
        Returns a queryset of Users who are optional approvers.
        """
        return User.objects.filter(
            approval_assignments__approval_request=self,
            approval_assignments__is_required=False
        )

    def add_approver(self, user, is_required=True, sequence_order=None,
                     assignment_source=None, assigned_by=None):
        """Thin wrapper — delegates to `services.core.approval.add_approver`."""
        from Tracker.services.core.approval import add_approver
        return add_approver(
            self, user,
            is_required=is_required,
            sequence_order=sequence_order,
            assignment_source=assignment_source,
            assigned_by=assigned_by,
        )

    def remove_approver(self, user):
        """Thin wrapper — delegates to `services.core.approval.remove_approver`."""
        from Tracker.services.core.approval import remove_approver
        return remove_approver(self, user)

    def set_approvers(self, users, is_required=True, assignment_source=None, assigned_by=None):
        """Thin wrapper — delegates to `services.core.approval.set_approvers`."""
        from Tracker.services.core.approval import set_approvers
        return set_approvers(
            self, users,
            is_required=is_required,
            assignment_source=assignment_source,
            assigned_by=assigned_by,
        )

    @classmethod
    def generate_approval_number(cls, tenant=None):
        """Auto-generate approval number: APR-YYYY-####

        Uses SELECT FOR UPDATE to prevent race conditions under concurrent load.
        """
        from Tracker.services.core.clock import plant_year
        from Tracker.utils.sequences import generate_next_sequence

        year = plant_year(tenant)   # the plant's year, not the server's (batch 61, 6)
        prefix = f"APR-{year}-"

        return generate_next_sequence(
            queryset=cls.objects,
            number_field='approval_number',
            prefix=prefix,
            padding=4,
            tenant=tenant
        )

    @classmethod
    def create_from_template(cls, content_object, template, requested_by, reason=None):
        """Thin wrapper — delegates to `services.core.approval.create_approval_from_template`."""
        from Tracker.services.core.approval import create_approval_from_template
        return create_approval_from_template(content_object, template, requested_by, reason=reason)

    def check_approval_status(self):
        """Thin wrapper — delegates to `services.core.approval.check_approval_status`."""
        from Tracker.services.core.approval import check_approval_status
        return check_approval_status(self)

    def update_status(self):
        """Thin wrapper — delegates to `services.core.approval.update_approval_status`."""
        from Tracker.services.core.approval import update_approval_status
        return update_approval_status(self)

    def trigger_content_object_update(self, status):
        """Thin wrapper — delegates to `services.core.approval.trigger_content_object_update`."""
        from Tracker.services.core.approval import trigger_content_object_update
        return trigger_content_object_update(self, status)

    def get_primary_approver(self):
        """Get first approver who approved"""
        response = self.responses.filter(decision=ApprovalDecision.APPROVED).first()
        return response.approver if response else None

    def get_pending_approvers(self):
        """Get list of users who haven't responded yet.

        For SEQUENTIAL approval, returns only the next approver in sequence.
        For PARALLEL approval, returns all pending approvers.
        """
        # A withdrawn response is no answer: that approver is waited on again.
        responded = set(self.responses.exclude(decision=ApprovalDecision.WITHDRAWN)
                        .values_list('approver_id', flat=True))

        # Get required approver assignments ordered by sequence
        assignments = self.approver_assignments.filter(
            is_required=True
        ).exclude(
            user_id__in=responded
        ).select_related('user').order_by('sequence_order', 'assigned_at')

        if self.sequence_type == SequenceTypes.SEQUENTIAL:
            # Only the open stage — its named users and its unclaimed groups' members.
            from Tracker.services.core.approval_stages import pending_users
            return pending_users(self)

        return [a.user for a in assignments]

    def is_overdue(self):
        """Check if approval is past due date"""
        from django.utils import timezone
        if self.status in [Approval_Status_Type.APPROVED, Approval_Status_Type.REJECTED, Approval_Status_Type.CANCELLED]:
            return False
        if not self.due_date:
            return False
        return timezone.now() > self.due_date

    def can_approve(self, user):
        """Check if user is authorized to approve. A SEQUENTIAL request lets only its
        open stage act (services/core/approval_stages.turn)."""
        if self.sequence_type == SequenceTypes.SEQUENTIAL and self.status == 'PENDING':
            from Tracker.services.core.approval_stages import turn
            return turn(self, user)[0]
        return self.is_eligible_somewhere(user)

    def is_eligible_somewhere(self, user):
        """Whether `user` is an approver on this request at any stage — assigned, or in
        an assigned group — whatever the turn."""
        # Check if user is assigned as approver (required or optional)
        if self.approver_assignments.filter(user=user).exists():
            return True

        # Check if user is in any assigned approver group (tenant-scoped)
        user_groups = user.get_tenant_groups() if hasattr(user, 'get_tenant_groups') else []
        if self.group_assignments.filter(group_id__in=[g.id for g in user_groups]).exists():
            return True

        return False

    def get_template(self):
        """The approval template this request was made from; for a request made before
        that was recorded, the type's default template."""
        if self.template_id:
            return self.template
        return ApprovalTemplate.default_for(self.approval_type)

    def save(self, *args, **kwargs):
        """Track status changes for signal detection."""
        # Only fetch the old row on update. Use `_state.adding`, not
        # `self.pk` — SecureModel assigns pks at instantiation, so
        # `if self.pk:` is always True and fires on insert too.
        if not self._state.adding:
            # The handle_approval_decision receiver cascades the decision only when
            # this is set, so read it whatever the tenant context (a task has none).
            # tenant-safe: pk lookup of this row itself (globally-unique UUID)
            old_status = (ApprovalRequest.all_tenants.filter(pk=self.pk)
                          .values_list('status', flat=True).first())
            if old_status is not None:
                self._old_status = old_status
        super().save(*args, **kwargs)

    def notify_approvers(self):
        """Thin wrapper — delegates to `services.core.approval.notify_approvers`."""
        from Tracker.services.core.approval import notify_approvers
        return notify_approvers(self)

    def notify_status_change(self, new_status):
        """Thin wrapper — delegates to `services.core.approval.notify_status_change`."""
        from Tracker.services.core.approval import notify_status_change
        return notify_status_change(self, new_status)

    def escalate(self):
        """Thin wrapper — delegates to `services.core.approval.escalate_approval`."""
        from Tracker.services.core.approval import escalate_approval
        return escalate_approval(self)


class ApprovalDecision(models.TextChoices):
    APPROVED = 'APPROVED', 'Approved'
    REJECTED = 'REJECTED', 'Rejected'
    DELEGATED = 'DELEGATED', 'Delegated'
    # The approver took their response back while the request was still open (with a
    # reason, kept as a RecordEdit of `decision`). They're waiting on again, and may
    # respond anew on the same row (user decision 2026-10-26, Corrections #17).
    WITHDRAWN = 'WITHDRAWN', 'Withdrawn'


class VerificationMethod(models.TextChoices):
    PASSWORD = 'PASSWORD', 'Password'
    SSO = 'SSO', 'SSO'
    NONE = 'NONE', 'None'


class ApprovalResponse(SecureModel):

    approval_request = models.ForeignKey(ApprovalRequest, on_delete=models.CASCADE, related_name='responses')
    approver = models.ForeignKey(User, on_delete=models.CASCADE, related_name='approval_responses')

    decision = models.CharField(max_length=20, choices=ApprovalDecision.choices)
    # Set at insert and never updated afterward (the immutability trigger refuses
    # that). A default rather than auto_now_add, so a seed can record a past
    # decision as it's made.
    decision_date = models.DateTimeField(default=timezone.now, editable=False)
    comments = models.TextField(null=True, blank=True)

    # Delegation
    delegated_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='delegated_approvals')

    # Signature capture
    signature_data = models.TextField(null=True, blank=True, help_text="Base64 encoded signature image (PNG)")
    signature_meaning = models.CharField(max_length=200, null=True, blank=True, help_text="e.g., 'I approve as QA Manager'")
    verified_at = models.DateTimeField(null=True, blank=True, help_text="When identity verification succeeded")
    verification_method = models.CharField(max_length=20, choices=VerificationMethod.choices, default=VerificationMethod.NONE)

    # Audit trail
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    self_approved = models.BooleanField(default=False, help_text="True if requester approved their own request")

    class Meta:
        ordering = ['-decision_date']
        verbose_name = 'Approval Response'
        verbose_name_plural = 'Approval Responses'
        unique_together = [['approval_request', 'approver']]

    def __str__(self):
        return f"{self.approver.get_full_name()} - {self.get_decision_display()} - {self.approval_request.approval_number}"

    @classmethod
    def submit_response(cls, approval_request, approver, decision, comments=None, signature_data=None, signature_meaning=None, password=None, ip_address=None):
        """Thin wrapper — delegates to `services.core.approval.submit_approval_response`."""
        from Tracker.services.core.approval import submit_approval_response
        return submit_approval_response(
            approval_request, approver, decision,
            comments=comments,
            signature_data=signature_data,
            signature_meaning=signature_meaning,
            password=password,
            ip_address=ip_address,
        )

    def delegate_to(self, delegatee, reason):
        """Thin wrapper — delegates to `services.core.approval.delegate_approval`."""
        from Tracker.services.core.approval import delegate_approval
        return delegate_approval(self, delegatee, reason)


class ApprovalTemplate(SecureModel):

    _is_versioned = True  # MIL-HDBK-61A (CCB process definition)

    template_name = models.CharField(max_length=100)
    approval_type = models.CharField(max_length=50, choices=Approval_Type.choices)

    # Default approvers
    default_approvers = models.ManyToManyField(User, related_name='default_approval_templates', blank=True)
    default_groups = models.ManyToManyField('TenantGroup', related_name='default_approval_templates', blank=True)
    default_threshold = models.IntegerField(null=True, blank=True)
    # Matched against `TenantGroup.name` character for character by
    # `services.core.approval.py` (`user_roles__group__name=...`). A name that
    # matches nothing assigns NOBODY and raises nothing, because a filter
    # returning no rows is not an error - so the example here has to be a real
    # group name. Real names carry spaces; the underscored form in
    # `groups.LEGACY_NAME_MAP` is a migration aid for old tenants and matches
    # no live group. Guarded by `tests/test_default_approval_templates.py`.
    auto_assign_by_role = models.CharField(
        max_length=50, null=True, blank=True,
        help_text="Exact group name to auto-assign, spaces included (e.g. 'QA Manager'). "
                  "A name that matches no group assigns nobody, silently.",
    )

    # Rules
    approval_flow_type = models.CharField(max_length=20, choices=ApprovalFlows.choices, default=ApprovalFlows.ALL_REQUIRED)
    delegation_policy = models.CharField(max_length=20, choices=ApprovalDelegation.choices, default=ApprovalDelegation.DISABLED)
    approval_sequence = models.CharField(max_length=20, choices=SequenceTypes.choices, default=SequenceTypes.PARALLEL)
    # A type can have several templates; the default is the one used when nothing names
    # a template (a document type without its own, a process, a PCR). One current
    # default per (tenant, type). (User decision 2026-10-29.)
    is_default = models.BooleanField(
        default=False,
        help_text="The template used for this approval type when nothing names another.")
    # The order a SEQUENTIAL approval goes in: stages, each a set of named users and/or
    # groups — [{"users": [user ids], "groups": [group ids]}, ...]. A stage is done when
    # every named user has approved and one member of each group has. Copied into
    # sequence_order on the request's assignments when a request is made, so editing
    # the template never re-orders one in flight. Ignored for PARALLEL. (User decision
    # 2026-10-29; services/core/approval_stages.py.)
    approval_stages = models.JSONField(
        default=list, blank=True,
        help_text="Ordered approval stages for a sequential template: "
                  "[{\"users\": [ids], \"groups\": [ids]}, ...].")
    allow_self_approval = models.BooleanField(default=False, help_text="Allow requesters to approve their own requests (requires justification)")

    # SLA
    default_due_days = models.IntegerField(default=5, help_text="Days until due date")
    escalation_days = models.IntegerField(null=True, blank=True, help_text="Days before escalation triggers")
    escalate_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='template_escalations')

    deactivated_at = models.DateTimeField(null=True, blank=True, help_text="Null = currently active")

    class Meta:
        ordering = ['template_name']
        verbose_name = 'Approval Template'
        verbose_name_plural = 'Approval Templates'
        permissions = [
            ("create_approval_template", "Can create approval templates"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'template_name'],
                condition=models.Q(is_current_version=True),
                name='approvaltemplate_tenant_name_uniq',
            ),
            models.UniqueConstraint(
                fields=['tenant', 'approval_type'],
                condition=models.Q(is_current_version=True, is_default=True),
                name='approvaltemplate_tenant_type_default_uniq',
            ),
        ]

    @classmethod
    def default_for(cls, approval_type):
        """The current tenant's current default template for `approval_type`, or None.

        A type whose only current template was made without the flag (an import, a
        test, anything predating defaults) still has that one as its default — with a
        single template there is nothing to choose between. Two or more need one flagged.
        """
        # tenant-safe: SecureManager .objects auto-scopes to the current tenant
        current = cls.objects.filter(approval_type=approval_type, is_current_version=True,
                                     archived=False)
        flagged = current.filter(is_default=True).first()
        if flagged is not None:
            return flagged
        candidates = list(current[:2])
        return candidates[0] if len(candidates) == 1 else None

    def __str__(self):
        return f"{self.template_name} ({self.get_approval_type_display()})"

    def create_new_version(self, *, user=None, change_description=None, **field_updates):
        """Thin wrapper — delegates to `services.core.approval_template.create_new_approval_template_version`."""
        from Tracker.services.core.approval_template import create_new_approval_template_version
        return create_new_approval_template_version(
            self, user=user, change_description=change_description, **field_updates,
        )

# ===== DOCUMENT MANAGEMENT =====

class DocumentType(SecureModel):
    """
    Configurable document types for categorization.

    Examples: SOP, Work Instruction, Drawing, Specification, Form, Policy, etc.

    DMS Compliance Features:
    - requires_approval: Whether documents must go through approval workflow
    - approval_template: Links to specific ApprovalTemplate for this document type
    - default_review_period_days: How often documents of this type should be reviewed
    - default_retention_days: How long documents must be retained (compliance)
    """

    _is_versioned = True  # IATF 7.5.3, AS9100D 7.5.3.2 — document type definition

    name = models.CharField(max_length=100, help_text="Display name (e.g., 'Standard Operating Procedure')")
    code = models.CharField(max_length=20, help_text="Short code for ID prefix (e.g., 'SOP', 'WI', 'DWG')")
    description = models.TextField(blank=True, help_text="Description of this document type")
    requires_approval = models.BooleanField(
        default=True,
        help_text="Whether documents of this type require approval before release"
    )

    # Link to approval workflow template (optional - defaults to DOCUMENT_RELEASE)
    approval_template = models.ForeignKey(
        'ApprovalTemplate',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='document_types',
        help_text="Approval template to use for this document type (defaults to DOCUMENT_RELEASE if not set)"
    )

    # DMS Compliance: Review and retention policies
    default_review_period_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Default number of days between reviews for documents of this type (e.g., 365 for annual review)"
    )
    default_retention_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Default retention period in days for documents of this type (e.g., 2555 for 7 years)"
    )

    class Meta:
        ordering = ['name']
        verbose_name = 'Document Type'
        verbose_name_plural = 'Document Types'
        # Partial — only the current version of a name/code combo is
        # enforced unique. Historical versions may share the same
        # tenant+name pair because `create_new_version` inserts a new
        # row with copied identifiers.
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'name'],
                condition=models.Q(is_current_version=True),
                name='documenttype_tenant_name_uniq',
            ),
            models.UniqueConstraint(
                fields=['tenant', 'code'],
                condition=models.Q(is_current_version=True),
                name='documenttype_tenant_code_uniq',
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.code})"


# The revision in force, said once: RELEASED and not deleted. The queryset filter and
# Documents.is_in_force both read it.
DOCUMENT_IN_FORCE = {'status': 'RELEASED', 'archived': False}


class DocumentsQuerySet(SecureQuerySet):
    """Which revisions count, in one home."""

    def in_force(self):
        """The revision in force: RELEASED and not deleted. Releasing a revision
        obsoletes the one before (services/core/documents.release_document), so a
        chain has one. A current-version filter alone printed a draft or in-review
        revision, or a deleted one, as the drawing in force (reports hunt r1 round 2,
        R3)."""
        return self.filter(**DOCUMENT_IN_FORCE)


def _documents_queryset(qs):
    return DocumentsQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class DocumentsManager(SecureManager):
    def get_queryset(self):
        return _documents_queryset(super().get_queryset())

    def in_force(self):
        return self.get_queryset().in_force()


class UnscopedDocumentsManager(UnscopedSecureManager):
    def get_queryset(self):
        return _documents_queryset(super().get_queryset())

    def in_force(self):
        return self.get_queryset().in_force()


class Documents(SecureModel):
    """
    Represents a file uploaded and optionally associated with any entity.

    This model supports version tracking and stores metadata about uploaded files such as
    whether the file is an image, who uploaded it, and when. File storage is dynamically
    structured for traceability and organization.

    This is core infrastructure used across all modules (MES, QMS, etc.) to attach
    controlled documents to any entity via GenericForeignKey.

    Fields:
        is_image (bool): Whether the uploaded file is an image.
        file_name (str): Logical filename (not necessarily the original) used to rename uploaded content.
        file (FileField): The actual file stored, path determined by `part_doc_upload_path`.
        upload_date (date): Date the file was uploaded.
        uploaded_by (ForeignKey): Reference to the User who uploaded the file.
        related_object (GenericForeignKey): Optional reference to the Object associated with this file.
        version (int): Simple version number to track document revisions.
        classification (str): Security classification level (PUBLIC, INTERNAL, CONFIDENTIAL, etc.)
        ai_readable (bool): Whether this document should be processed by AI/LLM features

    Storage:
        Files are stored under a directory tree like:
        parts_docs/part_<part_id>/<YYYY-MM-DD>/<file_name>.<ext>
    """

    _is_versioned = True  # IATF 7.5.3, AS9100D 7.5.3.2 — controlled document

    classification = models.CharField(max_length=20, choices=ClassificationLevel.choices,
                                      default=ClassificationLevel.INTERNAL,
                                      help_text="Security classification level for document access control", null=True,
                                      blank=False)

    # =========================================================================
    # ITAR / Export Control Fields
    # =========================================================================
    itar_controlled = models.BooleanField(
        default=False,
        help_text="Document contains ITAR-controlled technical data (22 CFR 120-130)"
    )
    """Indicates document is subject to ITAR export restrictions."""

    eccn = models.CharField(
        max_length=20,
        blank=True,
        help_text="Export Control Classification Number (e.g., EAR99, 3A001, 9A004.a)"
    )
    """
    ECCN from the Commerce Control List (CCL) for EAR-controlled items.
    Common values:
    - EAR99: No license required for most destinations
    - 3A001: Electronics
    - 9A004: Gas turbine engines
    - Empty: Not yet classified or not subject to EAR
    """

    export_control_reason = models.CharField(
        max_length=100,
        blank=True,
        help_text="Reason for export control classification (e.g., 'Contains defense article specs')"
    )
    """Brief explanation of why this document is export controlled."""

    # Set by the embedding task, not an edit (SecureModel.save).
    _updated_at_ignores = frozenset({'ai_readable'})
    ai_readable = models.BooleanField(default=False)

    is_image = models.BooleanField(default=False)

    file_name = models.CharField(max_length=50)

    file = models.FileField(upload_to=part_doc_upload_path)

    # The plant's day it was uploaded, set on insert (save) — `auto_now_add` stamped the
    # server's (UTC) date, tomorrow for an evening upload in New York (reports hunt 2a,
    # O2).
    upload_date = models.DateField(editable=False)

    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, auto_created=True)

    content_type = models.ForeignKey(ContentType, on_delete=models.SET_NULL, null=True, blank=True,
                                     help_text="Model of the object this document relates to")

    object_id = models.CharField(max_length=36, null=True, blank=True,
                                 help_text="ID of the object this document relates to (CharField for UUID compatibility)")

    content_object = GenericForeignKey('content_type', 'object_id')

    # Approval workflow fields
    status = models.CharField(
        max_length=20,
        choices=[
            ('DRAFT', 'Draft'),
            ('UNDER_REVIEW', 'Under Review'),
            ('APPROVED', 'Approved'),
            ('RELEASED', 'Released'),
            ('OBSOLETE', 'Obsolete'),
        ],
        default='DRAFT',
        help_text="Document workflow status"
    )
    approved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='documents_approved'
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    # Document type (optional - for categorization)
    document_type = models.ForeignKey(
        DocumentType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='documents',
        help_text="Type/category of document (e.g., SOP, Work Instruction)"
    )

    # Revision tracking
    change_justification = models.TextField(
        blank=True,
        help_text="Reason for this revision (required when creating new versions)"
    )

    # =========================================================================
    # DMS COMPLIANCE FIELDS
    # =========================================================================
    effective_date = models.DateField(
        null=True,
        blank=True,
        help_text="Date when this document version becomes effective (typically set on release)"
    )
    review_date = models.DateField(
        null=True,
        blank=True,
        help_text="Next scheduled review date (auto-calculated from document_type.default_review_period_days)"
    )
    obsolete_date = models.DateField(
        null=True,
        blank=True,
        help_text="Date when document was marked obsolete (set automatically on status change)"
    )
    retention_until = models.DateField(
        null=True,
        blank=True,
        help_text="Date until which this document must be retained (calculated from effective_date + retention_days)"
    )

    # The same managers as every SecureModel, carrying `.in_force()`.
    objects = DocumentsManager()
    unscoped = UnscopedDocumentsManager()
    all_tenants = UnscopedDocumentsManager()

    class Meta:
        # SecureModel's convention, restated because this Meta replaces its own: Django
        # internals use the unscoped manager (test_manager_scoping).
        base_manager_name = 'unscoped'
        default_manager_name = 'unscoped'
        verbose_name_plural = 'Documents'
        verbose_name = 'Document'
        permissions = [
            ("view_confidential_documents", "Can view confidential classification documents"),
            ("view_restricted_documents", "Can view restricted classification documents"),
            ("view_secret_documents", "Can view secret classification documents"),
            ("classify_documents", "Can change document classification level"),
            # Release and obsolete are the document controller's acts (ISO 9001 7.5.3):
            # approval says the content is right; release puts it in force from a date.
            ("release_documents", "Can release or obsolete a controlled document"),
        ]
        indexes = [
            models.Index(fields=['content_type', 'object_id'], name='documents_content_object_idx'),
            models.Index(fields=['status', 'created_at'], name='documents_status_created_idx'),
            models.Index(fields=['review_date'], name='documents_review_date_idx'),
            models.Index(fields=['retention_until'], name='documents_retention_idx'),
        ]

    def __str__(self):
        return self.file_name

    @property
    def is_in_force(self) -> bool:
        """This revision is the one in force (DOCUMENT_IN_FORCE, the rule in_force() reads)."""
        return all(getattr(self, k) == v for k, v in DOCUMENT_IN_FORCE.items())

    def save(self, *args, **kwargs):
        # Auto-fill, as auto_now_add did — on insert, always — but on the plant's day.
        if self._state.adding:
            from Tracker.services.core.clock import tenant_today
            self.upload_date = tenant_today(self.tenant if self.tenant_id else None)
        super().save(*args, **kwargs)

    def user_can_access(self, user):
        """Whether the user may access this document at its classification.

        Delegates to ExportControlService — the single source of truth for
        classification access (shared with SecureQuerySet.for_classification),
        so this can't drift from the queryset filter.
        """
        from Tracker.services.export_control import ExportControlService
        return ExportControlService.can_access_classification(user, self.classification)

    def get_access_level_for_user(self, user):
        """Access-level marker for this document. Delegates to
        ExportControlService (single source of truth)."""
        from Tracker.services.export_control import ExportControlService
        return ExportControlService.access_level_for_classification(user, self.classification)

    def auto_detect_properties(self, file=None):
        from Tracker.services.core.documents import auto_detect_document_properties
        return auto_detect_document_properties(self, file)

    def embed_async(self):
        """Dispatch embedding task and return AsyncResult. Wrap in transaction.on_commit when called inside a transaction."""
        from Tracker.services.core.documents import embed_document_async
        return embed_document_async(self)

    def embed_inline(self) -> bool:
        """Synchronously embed document text. Returns True if chunks were written, False if skipped."""
        from Tracker.services.core.documents import embed_document_inline
        return embed_document_inline(self)

    def _extract_text_from_file(self) -> str:
        """
        Extract text from various file formats (PDF, text files, etc.)
        Returns empty string if extraction fails
        """
        import os

        # Through the storage, not a local path: on S3 a stored file has none.
        file_ext = os.path.splitext(self.file.name)[1].lower()

        try:
            with self.file.open('rb') as fileobj:
                if file_ext == '.pdf':
                    return self._extract_pdf_text(fileobj)
                # Handle as text file
                return self._extract_text_file(fileobj)
        except Exception:
            return ""

    def _extract_pdf_text(self, fileobj) -> str:
        """Extract text from an open PDF file using PyPDF2"""
        try:
            import PyPDF2
            text = ""
            for page in PyPDF2.PdfReader(fileobj).pages:
                page_text = page.extract_text()
                if page_text:
                    text += page_text + "\n"

            # Remove null bytes that cause PostgreSQL issues
            text = text.replace('\x00', '')
            return text.strip()
        except ImportError:
            # PyPDF2 not available, return empty
            return ""
        except Exception:
            # PDF extraction failed
            return ""

    def _extract_text_file(self, fileobj) -> str:
        """Extract text from an open text file"""
        try:
            from django.conf import settings
            data = fileobj.read(settings.AI_EMBED_MAX_FILE_BYTES + 1)

            text = data.decode("utf-8", errors="ignore")
            # Remove null bytes that cause PostgreSQL issues
            text = text.replace('\x00', '')
            return text.strip()
        except Exception:
            return ""

    def log_access(self, user, request=None, action_type='view'):
        """Log document access to auditlog and compliance SIEM logger."""
        from Tracker.services.core.documents import log_document_access
        log_document_access(self, user, request, action_type)

    # =========================================================================
    # DMS COMPLIANCE PROPERTIES
    # =========================================================================

    @property
    def is_due_for_review(self):
        """Check if document is due for periodic review"""
        from Tracker.services.core.clock import tenant_today
        if not self.review_date:
            return False
        return tenant_today(self.tenant) >= self.review_date

    @property
    def is_past_retention(self):
        """Check if document is past its retention period (can be archived/deleted)"""
        from Tracker.services.core.clock import tenant_today
        if not self.retention_until:
            return False
        return tenant_today(self.tenant) > self.retention_until

    @property
    def days_until_review(self):
        """Days until next review (negative if overdue)"""
        from Tracker.services.core.clock import tenant_today
        if not self.review_date:
            return None
        return (self.review_date - tenant_today(self.tenant)).days

    def calculate_compliance_dates(self, effective_date=None):
        """
        Calculate review_date and retention_until based on document_type settings.
        Called automatically when document is released.

        Args:
            effective_date: Override effective date (defaults to today)
        """
        from datetime import timedelta
        from Tracker.services.core.clock import tenant_today

        if not effective_date:
            effective_date = tenant_today(self.tenant)

        self.effective_date = effective_date

        if self.document_type:
            # Calculate review date
            if self.document_type.default_review_period_days:
                self.review_date = effective_date + timedelta(days=self.document_type.default_review_period_days)

            # Calculate retention date
            if self.document_type.default_retention_days:
                self.retention_until = effective_date + timedelta(days=self.document_type.default_retention_days)

    def release(self, user, effective_date=None):
        """Delegate to release_document service."""
        from Tracker.services.core.documents import release_document
        release_document(self, user, effective_date)

    def mark_obsolete(self, user):
        """Delegate to mark_document_obsolete service."""
        from Tracker.services.core.documents import mark_document_obsolete
        mark_document_obsolete(self, user)

    def submit_for_approval(self, user):
        """Delegate to submit_document_for_approval service."""
        from Tracker.services.core.documents import submit_document_for_approval
        return submit_document_for_approval(self, user)

    @staticmethod
    def extract_text_from_file(file_path: str) -> str:
        try:
            from django.conf import settings
            with open(file_path, "rb") as f:
                data = f.read(settings.AI_EMBED_MAX_FILE_BYTES + 1)
            text = data.decode("utf-8", errors="ignore")
            text = text.replace('', '')
            return text.strip()
        except Exception:
            return ""


class DocumentLink(SecureModel):
    """Secondary association between a Document and any entity.

    Every Document already carries one *primary* owner via its own
    `content_type` / `object_id` GenericForeignKey (`Documents.content_object`).
    That single FK is unchanged and remains the canonical "where this document
    lives". `DocumentLink` layers *additional* targets on top so one controlled
    document — a shared cert, a legacy inspection sheet, a spec referenced from
    several parts — can surface from many unrelated entities without
    duplicating the row. Duplication is not an option here: `Documents` is
    `_is_versioned = True`, so a copy would fork the version chain and give one
    physical file N independent revision histories.

    Links are purely additive: they never gate or replace the primary
    association. They are folded into the customer access filter
    (`SecureManager._filter_by_relationship`, documents branch) so a document
    linked to an order/part/part-type a customer can already see becomes
    visible exactly as a primary-attached one would — and, because the link
    query is tenant-scoped via `.objects`, a link can never expose a document
    across tenants.

    Carried forward on versioning: when a composite parent re-versions and
    clones its attached documents (`clone_current_documents`), each clone
    inherits the source document's links; when a Document itself re-versions,
    a `revision_created` receiver copies its links onto the new version. Both
    mirror how the primary GFK already carries forward.
    """

    document = models.ForeignKey(
        'Documents', on_delete=models.CASCADE, related_name='links',
        help_text="The document being associated to an additional target.",
    )

    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE,
        help_text="Model of the additional target object (generic FK base).",
    )
    object_id = models.CharField(
        max_length=36,
        help_text="ID of the additional target (CharField for UUID compatibility).",
    )
    content_object = GenericForeignKey('content_type', 'object_id')

    class Meta:
        verbose_name = 'Document Link'
        verbose_name_plural = 'Document Links'
        constraints = [
            # Partial unique: one *live* link per (document, target). A
            # soft-deleted (archived) link does not block re-attaching — the
            # `attach` service revives the archived row instead of colliding.
            models.UniqueConstraint(
                fields=['tenant', 'document', 'content_type', 'object_id'],
                condition=models.Q(deleted_at__isnull=True),
                name='documentlink_tenant_doc_target_unique',
            ),
        ]
        indexes = [
            models.Index(fields=['content_type', 'object_id'], name='documentlink_target_idx'),
            models.Index(fields=['document'], name='documentlink_document_idx'),
        ]

    def __str__(self):
        return f"{self.document.file_name} → {self.content_object}"


# =============================================================================
# PERMISSION AUDIT TRAIL
# =============================================================================

class PermissionChangeLog(models.Model):
    """
    Audit trail for permission changes - important for QMS compliance.

    Tracks when permissions are added/removed from groups, who made the change,
    and why. Essential for answering "who had access to what, when?"
    """

    ACTION_CHOICES = [
        ('added', 'Permission Added'),
        ('removed', 'Permission Removed'),
        ('group_created', 'Group Created'),
        ('group_deleted', 'Group Deleted'),
    ]

    SOURCE_CHOICES = [
        ('migration', 'Database Migration'),
        ('post_migrate', 'Post-Migrate Signal'),
        ('management_cmd', 'Management Command'),
        ('admin_ui', 'Admin Interface'),
        ('api', 'API Call'),
    ]

    tenant = models.ForeignKey(
        'Tenant',
        on_delete=models.CASCADE,
        null=True,  # Null for system-wide changes (e.g., migrations)
        blank=True,
        related_name='permission_change_logs',
        help_text="Tenant scope for this change (null for system-wide operations)"
    )
    timestamp = models.DateTimeField(default=timezone.now, editable=False, db_index=True)
    changed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='permission_changes_made',
        help_text="User who made the change (null for system operations)"
    )

    group_name = models.CharField(max_length=150, db_index=True)
    permission_codename = models.CharField(
        max_length=255,
        blank=True,
        help_text="Permission codename (empty for group create/delete)"
    )

    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    source = models.CharField(
        max_length=20,
        choices=SOURCE_CHOICES,
        default='management_cmd'
    )

    reason = models.TextField(
        blank=True,
        help_text="Why this change was made"
    )

    # Metadata
    permissions_before = models.IntegerField(
        default=0,
        help_text="Number of permissions in group before change"
    )
    permissions_after = models.IntegerField(
        default=0,
        help_text="Number of permissions in group after change"
    )

    class Meta:
        ordering = ['-timestamp']
        verbose_name = 'Permission Change Log'
        verbose_name_plural = 'Permission Change Logs'
        indexes = [
            models.Index(fields=['group_name', '-timestamp']),
            models.Index(fields=['action', '-timestamp']),
            models.Index(fields=['tenant', '-timestamp'], name='permlog_tenant_time_idx'),
        ]

    def __str__(self):
        if self.permission_codename:
            return f"{self.get_action_display()}: {self.permission_codename} -> {self.group_name}"
        return f"{self.get_action_display()}: {self.group_name}"

    @classmethod
    def log_permission_added(cls, group_name: str, permission: str, source: str = 'management_cmd',
                              user=None, tenant=None, reason: str = '', before: int = 0, after: int = 0):
        """Log a permission being added to a group."""
        # Auto-derive tenant from user if not provided
        if tenant is None and user is not None:
            tenant = getattr(user, 'tenant', None)
        return cls.objects.create(
            tenant=tenant,
            group_name=group_name,
            permission_codename=permission,
            action='added',
            source=source,
            changed_by=user,
            reason=reason,
            permissions_before=before,
            permissions_after=after,
        )

    @classmethod
    def log_permission_removed(cls, group_name: str, permission: str, source: str = 'management_cmd',
                                user=None, tenant=None, reason: str = '', before: int = 0, after: int = 0):
        """Log a permission being removed from a group."""
        if tenant is None and user is not None:
            tenant = getattr(user, 'tenant', None)
        return cls.objects.create(
            tenant=tenant,
            group_name=group_name,
            permission_codename=permission,
            action='removed',
            source=source,
            changed_by=user,
            reason=reason,
            permissions_before=before,
            permissions_after=after,
        )

    @classmethod
    def log_group_created(cls, group_name: str, source: str = 'management_cmd',
                          user=None, tenant=None, reason: str = ''):
        """Log a group being created."""
        if tenant is None and user is not None:
            tenant = getattr(user, 'tenant', None)
        return cls.objects.create(
            tenant=tenant,
            group_name=group_name,
            permission_codename='',
            action='group_created',
            source=source,
            changed_by=user,
            reason=reason,
        )

    @classmethod
    def log_group_deleted(cls, group_name: str, source: str = 'management_cmd',
                          user=None, tenant=None, reason: str = ''):
        """Log a group being deleted."""
        if tenant is None and user is not None:
            tenant = getattr(user, 'tenant', None)
        return cls.objects.create(
            tenant=tenant,
            group_name=group_name,
            permission_codename='',
            action='group_deleted',
            source=source,
            changed_by=user,
            reason=reason,
        )
