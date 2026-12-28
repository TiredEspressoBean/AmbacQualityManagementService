"""
Per-scope viewsets for `NotificationRule` and `NotificationSchedule`,
plus the `ExternalContact` viewset and read-only catalog endpoints.

URL layout (registered in `PartsTrackerApp/urls.py`):
    /api/notifications/rules/tenant/             TenantRuleViewSet
    /api/notifications/rules/customer/           CustomerRuleViewSet
    /api/notifications/rules/personal/           PersonalRuleViewSet
    /api/notifications/schedules/tenant/         TenantScheduleViewSet
    /api/notifications/schedules/customer/       CustomerScheduleViewSet
    /api/notifications/schedules/personal/       PersonalScheduleViewSet
    /api/notifications/schedules/providers/      ScheduledContentProviderCatalogView
    /api/notifications/external-contacts/        ExternalContactViewSet
    /api/notifications/events/                   NotificationEventTypeCatalogView

Permission model (matches across rules and schedules — `edit_notification_rules`
is reused for both since they're managed by the same admin role):
  - Tenant + customer scopes: `TenantModelPermissions` action gating —
    view/add/change/delete_{notificationrule,notificationschedule}, held by the
    NOTIFICATION_ADMIN_PERMISSIONS roles (staff hold the view perms).
    (`edit_notification_rules` backs the models' `is_editable_by`, which no
    viewset calls — the model perms above are the gate.)
  - Personal scope: viewset filters to the request user's own rows; any
    authenticated user can manage their own without the permission.
"""
from __future__ import annotations

from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema_view, extend_schema
from rest_framework import filters, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from drf_spectacular.utils import extend_schema, inline_serializer

from Tracker.permissions import TenantAccessPermission, TenantModelPermissions
from Tracker.models import (
    ExternalContact,
    NotificationOutbox,
    NotificationRule,
    NotificationSchedule,
)
from Tracker.serializers.notifications import (
    CustomerRuleSerializer,
    ExternalContactSerializer,
    NotificationFeedItemSerializer,
    PersonalRuleSerializer,
    TenantRuleSerializer,
    issue_unsubscribe_token_if_enabling,
)
from Tracker.serializers.notification_schedule import (
    CustomerScheduleSerializer,
    PersonalScheduleSerializer,
    TenantScheduleSerializer,
)
from Tracker.serializers.csv_import import BaseCSVImportSerializer, create_import_serializer_for_model
from Tracker.viewsets.base import TenantScopedMixin
from Tracker.viewsets.scheduling_setup import ReviveOnCreateMixin
from Tracker.viewsets.mixins import CSVImportMixin, DataExportMixin


# =============================================================================
# Rule viewsets (one per scope).
# =============================================================================

class TenantRuleViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD over tenant-scoped rules. Filtered to the current tenant via
    `TenantScopedMixin`; further filtered to `scope_kind='tenant'` via the
    manager method so customer/personal rules don't leak through."""

    # Class-level queryset for drf-spectacular schema introspection (runs
    # without a tenant context). Real filtering happens in get_queryset.
    queryset = NotificationRule.all_tenants.none()
    serializer_class = TenantRuleSerializer
    # Model perms gate writes: tenant/customer rules are tenant configuration, so only
    # the NOTIFICATION_ADMIN_PERMISSIONS roles add/change/delete them (staff view).
    permission_classes = [IsAuthenticated, TenantAccessPermission, TenantModelPermissions]
    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    search_fields = ["name", "description", "event_code"]
    ordering_fields = ["created_at", "updated_at", "name", "priority"]
    ordering = ["priority", "-created_at"]

    def get_queryset(self):
        return NotificationRule.objects.tenant_rules()


# These three read `?customer=` straight off query_params in get_queryset
# rather than through django-filter, so it works at runtime but never reached
# the schema — which left callers passing it through a cast. Declared here so
# the generated client types it.
_customer_param = OpenApiParameter(
    name="customer",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.QUERY,
    required=False,
    description="Filter to one customer's rows.",
)


@extend_schema_view(list=extend_schema(parameters=[_customer_param]))
class CustomerRuleViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD over customer-scoped rules.

    Supports a `?customer=<uuid>` query param to filter to one customer's
    rules; without it, all customer-scoped rules in the tenant are returned.
    """

    queryset = NotificationRule.all_tenants.none()
    serializer_class = CustomerRuleSerializer
    # Model perms gate writes: tenant/customer rules are tenant configuration, so only
    # the NOTIFICATION_ADMIN_PERMISSIONS roles add/change/delete them (staff view).
    permission_classes = [IsAuthenticated, TenantAccessPermission, TenantModelPermissions]
    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    search_fields = ["name", "description", "event_code"]
    ordering_fields = ["created_at", "updated_at", "name", "priority"]
    ordering = ["priority", "-created_at"]

    def get_queryset(self):
        # tenant-safe: viewset request runs under TenantMiddleware ContextVar; SecureManager auto-scopes.
        qs = NotificationRule.objects.filter(scope_kind="customer", archived=False)
        customer_id = self.request.query_params.get("customer")
        if customer_id:
            qs = qs.filter(scope_customer_id=customer_id)
        return qs


class PersonalRuleViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD over the request user's own personal rules. Filtered to
    `owner_user=request.user` — users can't see or modify each other's
    personal rules."""

    queryset = NotificationRule.all_tenants.none()
    serializer_class = PersonalRuleSerializer
    permission_classes = [IsAuthenticated, TenantAccessPermission]
    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    search_fields = ["name", "description", "event_code"]
    ordering_fields = ["created_at", "updated_at", "name"]
    ordering = ["-created_at"]

    def get_queryset(self):
        return NotificationRule.objects.personal_rules_for(self.request.user)


# =============================================================================
# External contacts.
# =============================================================================

class _ExternalContactImportBase(BaseCSVImportSerializer):
    """A spreadsheet row that turns a contact on issues its unsubscribe token,
    exactly as the API does — the import writes the model directly, bypassing
    `ExternalContactSerializer.create/update`."""

    def create_instance(self, data):
        issue_unsubscribe_token_if_enabling(data, was_enabled=None)
        return super().create_instance(data)

    def update_instance(self, instance, data):
        issue_unsubscribe_token_if_enabling(data, was_enabled=instance.enabled)
        return super().update_instance(instance, data)


@extend_schema_view(list=extend_schema(parameters=[_customer_param]))
class ExternalContactViewSet(ReviveOnCreateMixin, TenantScopedMixin, CSVImportMixin, DataExportMixin,
                             viewsets.ModelViewSet):
    """CRUD over `ExternalContact` rows. Tenant-scoped via the mixin;
    customer FK validation handled at the serializer layer."""

    queryset = ExternalContact.all_tenants.none()
    serializer_class = ExternalContactSerializer
    # A contact is its email at its customer — the model's unique constraint. The
    # customer is found by company name.
    csv_import_serializer = create_import_serializer_for_model(
        ExternalContact, lookup_fields=['id', ('customer', 'email')],
        base=_ExternalContactImportBase, meta={'revive_key': ('customer', 'email')})
    # A deleted contact still holds its (customer, email) key; adding it again revives
    # the row rather than failing as a duplicate. (Disabling is the reversible switch.)
    revive_key = ('customer', 'email')
    # Model perms gate writes: contacts are notification config (who outside the
    # tenant gets mailed), so only the NOTIFICATION_ADMIN_PERMISSIONS roles manage them.
    permission_classes = [IsAuthenticated, TenantAccessPermission, TenantModelPermissions]
    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    search_fields = ["name", "email", "role"]
    ordering_fields = ["created_at", "updated_at", "name"]
    ordering = ["name"]

    def get_queryset(self):
        # tenant-safe: viewset request runs under TenantMiddleware ContextVar; SecureManager auto-scopes.
        qs = ExternalContact.objects.filter(archived=False)
        customer_id = self.request.query_params.get("customer")
        if customer_id:
            qs = qs.filter(customer_id=customer_id)
        return qs

    def perform_destroy(self, instance):
        # Archived, and unlinked from the rules and schedules that named it.
        from Tracker.services.core.notifications.contacts import archive_external_contact
        archive_external_contact(instance)


# =============================================================================
# Unsubscribe — a customer contact turns the emails off (public, by link).
# =============================================================================

_UNSUBSCRIBE_GONE = "This link has been used or is no longer valid."


class ExternalContactUnsubscribeView(APIView):
    """GET says whose emails would stop; POST stops them. Two steps, so a mail scanner
    fetching the link doesn't unsubscribe anyone (POST is also what a mail client's
    one-click List-Unsubscribe sends). No sign-in: the token is the credential, used
    once; rate-limited per client like the other public endpoints."""

    from rest_framework.permissions import AllowAny
    from Tracker.throttling import ClientIPScopedRateThrottle
    permission_classes = [AllowAny]
    authentication_classes = []   # no session, so no CSRF: the token is the credential
    throttle_classes = [ClientIPScopedRateThrottle]
    throttle_scope = "unsubscribe"

    _RESPONSE = inline_serializer(name="ExternalContactUnsubscribe", fields={
        "organization": serializers.CharField(),
        "email": serializers.EmailField(),
    })

    @staticmethod
    def _body(contact):
        return {"organization": contact.tenant.name, "email": contact.email}

    @extend_schema(responses={200: _RESPONSE, 404: inline_serializer(
        name="ExternalContactUnsubscribeGone", fields={"detail": serializers.CharField()})})
    def get(self, request, token):
        from Tracker.services.core.notifications.contacts import contact_for_token
        contact = contact_for_token(token)
        if contact is None:
            return Response({"detail": _UNSUBSCRIBE_GONE}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._body(contact))

    @extend_schema(request=None, responses={200: _RESPONSE, 404: inline_serializer(
        name="ExternalContactUnsubscribeGonePost", fields={"detail": serializers.CharField()})})
    def post(self, request, token):
        from Tracker.services.core.notifications.contacts import contact_for_token, unsubscribe
        contact = contact_for_token(token)
        if contact is None:
            return Response({"detail": _UNSUBSCRIBE_GONE}, status=status.HTTP_404_NOT_FOUND)
        unsubscribe(contact)
        return Response(self._body(contact))


# =============================================================================
# Event catalog (slice 1 stub kept; route stays the same).
# =============================================================================

class NotificationEventTypeCatalogView(APIView):
    """Returns the EVENT_REGISTRY catalog (event_code, label, description,
    domain, default_channels, default_on, supports_escalation).

    `supports_escalation` is derived from the ack registry — events without
    an ack predicate registration can't have escalation chains attached,
    so the rule editor disables that toggle for them.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: inline_serializer(
            name="NotificationEventTypeCatalog",
            many=True,
            fields={
                "code": serializers.CharField(),
                "label": serializers.CharField(),
                "domain": serializers.CharField(),
                "description": serializers.CharField(),
                "default_channels": serializers.ListField(child=serializers.CharField()),
                "default_on": serializers.BooleanField(),
                "supports_escalation": serializers.BooleanField(),
            },
        )}
    )
    def get(self, request):
        from Tracker.services.core.notifications import EVENT_REGISTRY
        from Tracker.services.core.notifications.escalation import (
            list_acknowledged_events,
        )

        ack_events = set(list_acknowledged_events())

        entries = [
            {
                "code": event.code,
                "label": event.label,
                "domain": event.domain,
                "description": event.description,
                "default_channels": list(event.default_channels),
                "default_on": event.default_on,
                "supports_escalation": event.code in ack_events,
            }
            for event in EVENT_REGISTRY.values()
        ]
        return Response(entries, status=status.HTTP_200_OK)


# =============================================================================
# Schedule viewsets (one per scope).
# =============================================================================

class TenantScheduleViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD over tenant-scoped scheduled notifications."""

    queryset = NotificationSchedule.all_tenants.none()
    serializer_class = TenantScheduleSerializer
    # Model perms gate writes: tenant/customer schedules are tenant configuration, so only
    # the NOTIFICATION_ADMIN_PERMISSIONS roles add/change/delete them (staff view).
    permission_classes = [IsAuthenticated, TenantAccessPermission, TenantModelPermissions]
    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    search_fields = ["name", "description", "provider_kind"]
    ordering_fields = ["created_at", "updated_at", "name", "cadence"]
    ordering = ["-created_at"]
    # Preview writes nothing: gated as editing a schedule, not as adding one.
    action_permissions = {"preview": ["change_notificationschedule"]}
    crud_exempt_actions = {"preview"}

    @extend_schema(
        request=inline_serializer(name="SchedulePreviewInput", fields={
            "provider_kind": serializers.CharField(),
            "provider_params": serializers.JSONField(required=False),
            "recipient": serializers.IntegerField(help_text="The user to preview it for."),
        }),
        responses={200: inline_serializer(name="SchedulePreview", fields={
            "nothing_due": serializers.BooleanField(),
            "subject": serializers.CharField(allow_blank=True),
            "text": serializers.CharField(allow_blank=True),
            "html": serializers.CharField(allow_blank=True),
        })},
        description="What this report would send one recipient now — nothing is written "
                    "or sent. nothing_due means they'd get no message.",
    )
    @action(detail=False, methods=["post"], url_path="preview")
    def preview(self, request):
        from Tracker.models import User
        from Tracker.services.core.notifications.scheduled_content import (
            UnknownProviderError, get_provider,
        )
        from rest_framework.exceptions import ValidationError as DRFValidationError
        try:
            provider = get_provider(request.data.get("provider_kind") or "")
        except UnknownProviderError:
            return Response({"detail": "Unknown report."}, status=status.HTTP_400_BAD_REQUEST)
        if "tenant" not in provider.allowed_scopes:
            return Response({"detail": f"{provider.title} isn't a tenant report."},
                            status=status.HTTP_400_BAD_REQUEST)
        # An active member here, wherever homed (the one membership rule).
        from Tracker.services.core.tenant_membership import active_member_q
        try:
            recipient = User.objects.filter(  # tenant-safe: membership filter
                active_member_q(request.tenant), pk=int(request.data.get("recipient") or 0)).first()
        except (TypeError, ValueError):
            recipient = None
        if recipient is None:
            return Response({"detail": "Pick someone in this organisation to preview for."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            params = provider.validate_params(request.data.get("provider_params") or {},
                                              tenant=request.tenant)
        except DRFValidationError as e:
            return Response({"provider_params": e.detail}, status=status.HTTP_400_BAD_REQUEST)
        params = provider.prepare(validated_params=params, tenant=request.tenant)
        content = provider.build_content(validated_params=params, tenant=request.tenant,
                                         recipient=recipient)
        if content is None:
            return Response({"nothing_due": True, "subject": "", "text": "", "html": ""})
        return Response({"nothing_due": False, "subject": content.subject,
                         "text": content.text, "html": content.html})

    @extend_schema(parameters=[OpenApiParameter(
        "provider_kind", str, description="Only schedules of this report (e.g. training_due).")])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        qs = NotificationSchedule.objects.tenant_schedules()
        kind = self.request.query_params.get("provider_kind")
        if kind:
            qs = qs.filter(provider_kind=kind)
        return qs


@extend_schema_view(list=extend_schema(parameters=[_customer_param]))
class CustomerScheduleViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD over customer-scoped scheduled notifications.

    Supports `?customer=<uuid>` to filter to one customer's schedules.
    """

    queryset = NotificationSchedule.all_tenants.none()
    serializer_class = CustomerScheduleSerializer
    # Model perms gate writes: tenant/customer schedules are tenant configuration, so only
    # the NOTIFICATION_ADMIN_PERMISSIONS roles add/change/delete them (staff view).
    permission_classes = [IsAuthenticated, TenantAccessPermission, TenantModelPermissions]
    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    search_fields = ["name", "description", "provider_kind"]
    ordering_fields = ["created_at", "updated_at", "name", "cadence"]
    ordering = ["-created_at"]

    def get_queryset(self):
        # tenant-safe: viewset request runs under TenantMiddleware ContextVar; SecureManager auto-scopes.
        qs = NotificationSchedule.objects.filter(
            scope_kind="customer", archived=False,
        )
        customer_id = self.request.query_params.get("customer")
        if customer_id:
            qs = qs.filter(scope_customer_id=customer_id)
        return qs


class PersonalScheduleViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD over the request user's own personal schedules.

    Filtered to `owner_user=request.user` — users can't see or modify each
    other's scheduled subscriptions. Used by `/profile/notifications` to
    let customers self-manage their digest cadence.
    """

    queryset = NotificationSchedule.all_tenants.none()
    serializer_class = PersonalScheduleSerializer
    permission_classes = [IsAuthenticated, TenantAccessPermission]
    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    search_fields = ["name", "description", "provider_kind"]
    ordering_fields = ["created_at", "updated_at", "name"]
    ordering = ["-created_at"]

    def get_queryset(self):
        return NotificationSchedule.objects.personal_schedules_for(self.request.user)


# =============================================================================
# Scheduled content provider catalog
# =============================================================================

class ScheduledContentProviderCatalogView(APIView):
    """Returns the registered ScheduledContentProvider catalog.

    Used by the schedule editor UI to populate the provider dropdown and
    render dynamic param fields (via the provider's `param_serializer_class`
    field metadata).
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: inline_serializer(
            name="ScheduledContentProviderCatalog",
            many=True,
            fields={
                "name": serializers.CharField(),
                "title": serializers.CharField(),
                "description": serializers.CharField(),
                "params_schema": serializers.JSONField(),
                "allowed_scopes": serializers.ListField(child=serializers.CharField()),
            },
        )}
    )
    def get(self, request):
        from Tracker.services.core.notifications.scheduled_content import (
            get_all_providers,
        )

        entries = []
        for provider in get_all_providers().values():
            param_serializer = provider.param_serializer_class()
            params_schema = {
                field_name: {
                    "type": field.__class__.__name__,
                    "required": field.required,
                    "help_text": getattr(field, "help_text", "") or "",
                }
                for field_name, field in param_serializer.fields.items()
            }
            entries.append({
                "name": provider.name,
                "title": provider.title,
                "description": provider.description,
                "params_schema": params_schema,
                # The editors offer a report only on the scopes it may be scheduled on.
                "allowed_scopes": list(provider.allowed_scopes),
            })
        return Response(entries, status=status.HTTP_200_OK)




# =============================================================================
# In-app notification feed — the reader for what InAppChannel writes.
# =============================================================================

class NotificationFeedViewSet(TenantScopedMixin, viewsets.ReadOnlyModelViewSet):
    """The request user's in-app notification feed.

    InAppChannel does no wire delivery — the outbox row IS the notification,
    and this endpoint is the reader it was written toward. Self-scoped like
    PersonalRuleViewSet: any authenticated user reads their own rows; the
    admin-only NotificationOutbox CRUD perms deliberately don't apply (this
    is a /me-style surface, not outbox administration).

    The AWARENESS surface (ephemeral, mark-read), distinct from /inbox's
    COMMITMENTS (owned, due-dated work items). Kept separate by design.
    """

    queryset = NotificationOutbox.all_tenants.none()
    serializer_class = NotificationFeedItemSerializer
    permission_classes = [IsAuthenticated, TenantAccessPermission]
    filter_backends = [filters.OrderingFilter]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return NotificationOutbox.objects.none()
        # tenant-safe: request runs under TenantMiddleware ContextVar; SecureManager auto-scopes.
        qs = NotificationOutbox.objects.filter(
            user=self.request.user,
            channel='in_app',
            archived_at__isnull=True,
            is_test=False,
        ).exclude(status__in=['failed', 'cancelled', 'suppressed'])
        if self.request.query_params.get('unread', '').lower() == 'true':
            qs = qs.filter(read_at__isnull=True)
        return qs

    @extend_schema(
        description="Number of unread in-app notifications for the current user.",
        responses={200: inline_serializer(
            name='NotificationUnreadCount',
            fields={'unread': serializers.IntegerField()},
        )},
    )
    @action(detail=False, methods=['get'], url_path='unread-count')
    def unread_count(self, request):
        return Response({'unread': self.get_queryset().filter(read_at__isnull=True).count()})

    @extend_schema(
        description="Mark one notification as read (idempotent).",
        request=None,
        responses={200: NotificationFeedItemSerializer},
    )
    @action(detail=True, methods=['post'], url_path='mark-read')
    def mark_read(self, request, pk=None):
        row = self.get_object()
        if row.read_at is None:
            row.read_at = timezone.now()
            row.save(update_fields=['read_at', 'updated_at'])
        return Response(self.get_serializer(row).data)

    @extend_schema(
        description="Mark every unread in-app notification as read.",
        request=None,
        responses={200: inline_serializer(
            name='NotificationMarkAllRead',
            fields={'marked': serializers.IntegerField()},
        )},
    )
    @action(detail=False, methods=['post'], url_path='mark-all-read')
    def mark_all_read(self, request):
        marked = self.get_queryset().filter(read_at__isnull=True).update(
            read_at=timezone.now(),
        )
        return Response({'marked': marked})
