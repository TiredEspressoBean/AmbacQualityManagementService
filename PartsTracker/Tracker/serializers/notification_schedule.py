"""
Per-scope serializers for `NotificationSchedule`.

Three serializer classes — `TenantScheduleSerializer`,
`CustomerScheduleSerializer`, `PersonalScheduleSerializer` — each exposes
only the fields valid for its scope. Mirrors the per-scope rule serializer
pattern (`Tracker.serializers.notifications`) so the polymorphic shape is
enforced at the API boundary, not just the DB CHECK constraint.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from rest_framework import serializers

from Tracker.models import (
    Companies,
    ExternalContact,
    NotificationSchedule,
    SCOPE_CUSTOMER,
    SCOPE_PERSONAL,
    SCOPE_TENANT,
    TenantGroup,
)
from Tracker.serializers.fields import TenantScopedPrimaryKeyRelatedField

User = get_user_model()


# =============================================================================
# Shared base
# =============================================================================

class _BaseScheduleSerializer(serializers.ModelSerializer):
    """Fields common to every scope variant."""

    class Meta:
        model = NotificationSchedule
        fields = [
            "id",
            "name",
            "description",
            "enabled",
            "provider_kind",
            "provider_params",
            "cadence",
            "day_of_week",
            "day_of_month",
            "time_of_day",
            "timezone",
            "channels",
            "last_fired_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "last_fired_at", "created_at", "updated_at"]

    def validate_channels(self, value):
        # In-app is the channel that delivers with email off (the default deployment).
        if not isinstance(value, list) or not value:
            raise serializers.ValidationError("Pick at least one channel.")
        unknown = [c for c in value if c not in SCHEDULE_CHANNELS]
        if unknown:
            raise serializers.ValidationError(f"Unknown channel: {unknown[0]!r}.")
        return list(dict.fromkeys(value))

    def _check_report(self, attrs, scope: str):
        """The report must be allowed on this scope, and its params are the provider's to
        judge — at write time, not at the first fire (which only logs a bad one and sends
        nothing). Checked on create, and on an edit only when the report or its params
        change: an enable toggle doesn't re-judge what was saved before."""
        if self.instance is not None and "provider_kind" not in attrs and "provider_params" not in attrs:
            return
        kind = attrs.get("provider_kind", getattr(self.instance, "provider_kind", None))
        if not kind:
            return
        from Tracker.services.core.notifications.scheduled_content import (
            UnknownProviderError, get_provider,
        )
        try:
            provider = get_provider(kind)
        except UnknownProviderError:
            raise serializers.ValidationError({"provider_kind": f"Unknown report: {kind!r}."})
        if scope not in provider.allowed_scopes:
            # A report about the tenant's own people on a personal or customer schedule
            # would hand it to whoever subscribed (review 2026-11-30).
            raise serializers.ValidationError(
                {"provider_kind": f"{provider.title} can't be scheduled here."})
        request = self.context.get("request")
        tenant = getattr(request, "tenant", None)
        if tenant is None:
            return
        params = dict(attrs.get("provider_params", getattr(self.instance, "provider_params", None)) or {})
        stored_keys = set(params)
        # The customer a schedule reports on is its scope's, or the owner's own company —
        # forced, never what the params say (forced_customer_id; security hotfix 12/17:
        # a portal user sent another company's id and got its orders every fire).
        from Tracker.services.core.notifications.schedule import forced_customer_id
        customer = attrs.get("scope_customer", getattr(self.instance, "scope_customer", None))
        owner = getattr(self.instance, "owner_user", None) or getattr(request, "user", None)
        forced = forced_customer_id(
            customer_scoped=scope == SCOPE_CUSTOMER, scope_customer_id=getattr(customer, "pk", None),
            personal=scope == SCOPE_PERSONAL, owner=owner)
        takes_customer = "customer_id" in provider.param_serializer_class().fields
        if forced is not None:
            if params.get("customer_id") not in (None, "", forced):
                raise serializers.ValidationError(
                    {"provider_params": "This schedule reports on its own customer; another "
                                        "company can't be chosen."})
            params["customer_id"] = forced
        elif scope == SCOPE_PERSONAL and takes_customer:
            # No company of the owner's own: a portal user can't name one; an internal
            # user chooses which customer's orders (they can see them all already).
            # Portal or not by the account type, never by a group's name.
            from Tracker.services.core.user import is_portal_user
            if "customer_id" not in params or (owner is not None and is_portal_user(owner)):
                raise serializers.ValidationError(
                    {"provider_kind": f"{provider.title} is for customer accounts: it reports "
                                      f"on your company's orders."})
        try:
            cleaned = provider.validate_params(params, tenant=tenant)
        except serializers.ValidationError as e:
            raise serializers.ValidationError({"provider_params": e.detail})
        # The merged customer isn't stored: it's the scope's, or the owner's, at each fire.
        attrs["provider_params"] = {k: _jsonable(v) for k, v in cleaned.items()
                                    if scope == SCOPE_TENANT or k != "customer_id" or k in stored_keys}

    def create(self, validated_data):
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            validated_data["created_by"] = request.user
        return super().create(validated_data)


SCHEDULE_CHANNELS = ("in_app", "email")


def _jsonable(value):
    """Validated params are stored as JSON: UUIDs (alone or in a list) as strings."""
    from uuid import UUID
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return str(value) if isinstance(value, UUID) else value


# =============================================================================
# Tenant-scoped
# =============================================================================

class TenantScheduleSerializer(_BaseScheduleSerializer):
    """Admin-authored, internal recipients only."""

    recipient_users = TenantScopedPrimaryKeyRelatedField(
        many=True,
        required=False,
        queryset=User.objects.all(),
    )
    recipient_groups = TenantScopedPrimaryKeyRelatedField(
        many=True,
        required=False,
        queryset=TenantGroup.objects.all(),  # tenant-safe: TenantScopedPrimaryKeyRelatedField filters to tenant
    )

    class Meta(_BaseScheduleSerializer.Meta):
        fields = _BaseScheduleSerializer.Meta.fields + [
            "recipient_users",
            "recipient_groups",
            # Every active staff user, resolved at each fire.
            "recipient_all_staff",
        ]

    def validate(self, attrs):
        attrs["scope_kind"] = SCOPE_TENANT
        self._check_report(attrs, SCOPE_TENANT)
        return attrs


# =============================================================================
# Customer-scoped
# =============================================================================

class CustomerScheduleSerializer(_BaseScheduleSerializer):
    """Admin-authored, routes to one customer org's recipients (users,
    groups, or ExternalContacts at that customer)."""

    scope_customer = TenantScopedPrimaryKeyRelatedField(
        queryset=Companies.unscoped.all(),
        required=True,
    )
    recipient_users = TenantScopedPrimaryKeyRelatedField(
        many=True,
        required=False,
        queryset=User.objects.all(),
    )
    recipient_groups = TenantScopedPrimaryKeyRelatedField(
        many=True,
        required=False,
        queryset=TenantGroup.objects.all(),  # tenant-safe: TenantScopedPrimaryKeyRelatedField filters to tenant
    )
    recipient_external = TenantScopedPrimaryKeyRelatedField(
        many=True,
        required=False,
        queryset=ExternalContact.unscoped.filter(archived=False),  # tenant-safe: TenantScopedPrimaryKeyRelatedField filters to tenant; a deleted contact is refused
    )

    class Meta(_BaseScheduleSerializer.Meta):
        fields = _BaseScheduleSerializer.Meta.fields + [
            "scope_customer",
            "recipient_users",
            "recipient_groups",
            "recipient_external",
        ]

    def validate(self, attrs):
        attrs["scope_kind"] = SCOPE_CUSTOMER
        self._check_report(attrs, SCOPE_CUSTOMER)
        # Belt-and-suspenders cross-tenant guard: external contacts must
        # belong to the same customer as scope_customer (mirrors the
        # customer rule serializer check), PATCH included.
        from Tracker.serializers.notifications import customer_contact_pair
        external, customer = customer_contact_pair(self.instance, attrs)
        if customer and external:
            mismatched = [c for c in external if c.customer_id != customer.id]
            if mismatched:
                raise serializers.ValidationError({
                    "recipient_external": (
                        "All external contacts must belong to the schedule's "
                        "scope_customer."
                    ),
                })
        return attrs


# =============================================================================
# Personal
# =============================================================================

class PersonalScheduleSerializer(_BaseScheduleSerializer):
    """User-authored. Owner is the implicit recipient — no recipient_*
    fields are exposed. `owner_user` is stamped from the request user at
    create time and read-only thereafter."""

    owner_user = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta(_BaseScheduleSerializer.Meta):
        fields = _BaseScheduleSerializer.Meta.fields + ["owner_user"]

    def validate(self, attrs):
        attrs["scope_kind"] = SCOPE_PERSONAL
        self._check_report(attrs, SCOPE_PERSONAL)
        return attrs

    def create(self, validated_data):
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            raise serializers.ValidationError(
                "Personal schedules require an authenticated user."
            )
        validated_data["owner_user"] = request.user
        return super().create(validated_data)
