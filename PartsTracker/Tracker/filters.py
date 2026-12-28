from django_filters import BaseInFilter, CharFilter
from django_filters.widgets import QueryArrayWidget
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from django.db.models import Q
import django_filters

from .models import Parts, Orders, Steps, PartTypes, WorkOrder, User, Companies, Documents, TimeEntry, QuarantineDisposition


class CharInFilter(BaseInFilter, CharFilter):
    pass


class TenantFilterMixin:
    """
    Mixin that provides tenant-scoped querysets for ModelChoiceFilters.

    Filters the queryset based on the request's tenant context.
    """

    def get_tenant(self):
        """Get tenant from request context."""
        request = getattr(self, 'request', None)
        if request:
            return getattr(request, 'tenant', None)
        return None

    def filter_by_tenant(self, queryset):
        """Filter queryset by current tenant."""
        tenant = self.get_tenant()
        from django.contrib.auth import get_user_model
        if tenant and queryset.model is get_user_model():
            # People are the tenant's members, wherever homed (the one membership rule).
            from Tracker.services.core.tenant_membership import tenant_user_q
            return queryset.filter(tenant_user_q(tenant)).distinct()
        if tenant and hasattr(queryset.model, 'tenant'):
            return queryset.filter(tenant=tenant)
        return queryset

class PartFilter(TenantFilterMixin, django_filters.FilterSet):
    status__in = CharInFilter(
        field_name="part_status",
        lookup_expr="in",
        widget=QueryArrayWidget(),
    )

    archived = django_filters.BooleanFilter()

    # Several parts by id — a page handed a list of parts loads them in one request.
    # Repeated keys (?id__in=a&id__in=b), as the generated client sends an array.
    id__in = CharInFilter(field_name="id", lookup_expr="in", widget=QueryArrayWidget())

    # Module-level ModelChoiceFilter querysets use `unscoped` so import
    # doesn't trip SecureManager (no tenant context at import time). The
    # runtime queryset is set per-request in __init__ via filter_by_tenant,
    # which does tenant-scope via the user's current tenant.
    order = django_filters.ModelChoiceFilter(queryset=Orders.unscoped.none())
    step = django_filters.ModelChoiceFilter(queryset=Steps.unscoped.none())
    part_type = django_filters.ModelChoiceFilter(queryset=PartTypes.unscoped.none())
    work_order = django_filters.ModelChoiceFilter(queryset=WorkOrder.unscoped.none())
    requires_sampling = django_filters.BooleanFilter()

    # Filter for parts that need QA (require sampling but don't have a PASS report)
    needs_qa = django_filters.BooleanFilter(method='filter_needs_qa')

    # Drop parts that have left the line (scrapped/cancelled/shipped/etc.) — for
    # "live work" lists like the batch cohort, where a terminal part shouldn't
    # be selectable.
    exclude_terminal = django_filters.BooleanFilter(method='filter_exclude_terminal')

    created_at__gte = django_filters.DateTimeFilter(field_name="created_at", lookup_expr="gte")
    created_at__lte = django_filters.DateTimeFilter(field_name="created_at", lookup_expr="lte")

    ERP_id = django_filters.CharFilter(lookup_expr="icontains")

    def filter_needs_qa(self, queryset, name, value):
        """
        Filter parts that need QA inspection.

        This queryset filter mirrors the Parts.needs_qa property logic:
        - True = requires_sampling but no PASS QA report (needs inspection)
        - False = has at least one PASS QA report (QA completed)

        See Parts.needs_qa and Parts.qa_completed properties for the single
        source of truth on QA status semantics.
        """
        # "Passed" means at the part's current step, this visit — not any PASS ever
        # (services/qms/qa_status.py).
        from Tracker.services.qms.qa_status import with_qa_passed
        if value is True:
            return with_qa_passed(queryset.filter(requires_sampling=True)).filter(_qa_passed=False)
        elif value is False:
            return with_qa_passed(queryset.filter(requires_sampling=True)).filter(_qa_passed=True)
        return queryset

    def filter_exclude_terminal(self, queryset, name, value):
        """Exclude parts in a terminal status when value is True.

        Uses the canonical TERMINAL_PART_STATUSES so the FE doesn't have to
        track the (evolving) set of terminal statuses itself.
        """
        if value is True:
            from Tracker.services.mes.parts import TERMINAL_PART_STATUSES
            return queryset.exclude(part_status__in=list(TERMINAL_PART_STATUSES))
        return queryset

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Apply tenant filtering to ModelChoiceFilter querysets
        self.filters['order'].queryset = self.filter_by_tenant(Orders.objects.all())
        self.filters['step'].queryset = self.filter_by_tenant(Steps.objects.all())
        self.filters['part_type'].queryset = self.filter_by_tenant(PartTypes.objects.all())
        self.filters['work_order'].queryset = self.filter_by_tenant(WorkOrder.objects.all())

    class Meta:
        model = Parts
        fields = [
            "archived", "requires_sampling",
            "order", "step", "part_type", "work_order",
            "created_at__gte", "created_at__lte",
            "ERP_id", "status__in", "needs_qa", "exclude_terminal"
        ]

class OrderFilter(TenantFilterMixin, django_filters.FilterSet):
    status = django_filters.CharFilter(lookup_expr='icontains')
    archived = django_filters.BooleanFilter()

    customer = django_filters.ModelChoiceFilter(queryset=User.objects.none())  # User isn't SecureModel; default manager is safe
    company = django_filters.ModelChoiceFilter(queryset=Companies.unscoped.none())

    created_at__gte = django_filters.DateTimeFilter(field_name="created_at", lookup_expr='gte')
    created_at__lte = django_filters.DateTimeFilter(field_name="created_at", lookup_expr='lte')

    estimated_completion__gte = django_filters.DateTimeFilter(field_name="estimated_completion", lookup_expr='gte')
    estimated_completion__lte = django_filters.DateTimeFilter(field_name="estimated_completion", lookup_expr='lte')

    active_pipeline = django_filters.BooleanFilter(method='filter_active_pipeline')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Apply tenant filtering to ModelChoiceFilter querysets.
        # Use unscoped because filter_by_tenant handles tenant scoping.
        # Customers are the portal accounts (never found by a group's name).
        self.filters['customer'].queryset = self.filter_by_tenant(
            User.objects.filter(user_type='PORTAL')
        )
        self.filters['company'].queryset = self.filter_by_tenant(Companies.unscoped.all())

    def filter_active_pipeline(self, queryset, name, value):
        """
        Filter to show only actionable orders:
        - Orders with no milestone set are always included (local orders)
        - Orders with a milestone are included only if the milestone is active
          (is_active=True, meaning in-progress, not closed/tabled/completed)

        Uses native Milestone.is_active flag. Falls back to legacy HubSpot filter
        for orders that only have current_hubspot_gate set (transition period).
        """
        if value:
            return queryset.filter(
                Q(current_milestone__isnull=True, hubspot_deal_id__isnull=True) |
                Q(current_milestone__isnull=True, hubspot_deal_id='') |
                Q(current_milestone__is_active=True) |
                # Legacy fallback: orders with HubSpot gate but no milestone yet
                Q(current_milestone__isnull=True, current_hubspot_gate__stage_name__startswith='Gate')
            )
        return queryset

    class Meta:
        model = Orders
        fields = [
            'status', 'archived',
            'customer', 'company', 'created_at__gte', 'created_at__lte',
            'estimated_completion__gte', 'estimated_completion__lte',
            'active_pipeline'
        ]


class UserFilter(TenantFilterMixin, django_filters.FilterSet):
    """Filter for User model"""
    username = django_filters.CharFilter(lookup_expr='icontains')
    first_name = django_filters.CharFilter(lookup_expr='icontains')
    last_name = django_filters.CharFilter(lookup_expr='icontains')
    email = django_filters.CharFilter(lookup_expr='icontains')
    is_staff = django_filters.BooleanFilter()
    is_active = django_filters.BooleanFilter()
    # No `archived`: User has no such field (filtering on it raised a 500). Removing
    # someone suspends their membership here; is_active is the account's switch.
    user_type = django_filters.ChoiceFilter(choices=User.UserType.choices)

    parent_company = django_filters.ModelChoiceFilter(queryset=Companies.unscoped.none())
    # Contacts at a company for one purpose (who gets the SCAR, who to chase).
    contact_role = django_filters.ChoiceFilter(choices=User.CONTACT_ROLE_CHOICES)

    date_joined__gte = django_filters.DateTimeFilter(field_name="date_joined", lookup_expr="gte")
    date_joined__lte = django_filters.DateTimeFilter(field_name="date_joined", lookup_expr="lte")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Apply tenant filtering to ModelChoiceFilter querysets
        self.filters['parent_company'].queryset = self.filter_by_tenant(Companies.objects.all())

    class Meta:
        model = User
        fields = [
            "username", "first_name", "last_name", "email",
            "is_staff", "is_active", "user_type",
            "parent_company",
            "date_joined__gte", "date_joined__lte"
        ]


class DocumentFilter(TenantFilterMixin, django_filters.FilterSet):
    """Documents filter.

    `content_type` + `object_id` are *coordinated*: filtering by a target
    object (both supplied) returns documents attached to it via the primary
    GFK OR via a secondary `DocumentLink` — so "documents for X" means the same
    thing whether the doc is primary-attached or linked. Supplying only one of
    the pair preserves the prior independent-field behavior, and every other
    field filters normally.

    The coordination can't live in per-field filters (django-filter applies
    each independently, so an independent `content_type=` AND would exclude the
    linked docs whose primary content_type differs). Hence the `filter_queryset`
    override.
    """

    class Meta:
        model = Documents
        fields = ["content_type", "object_id", "is_image", "status", "document_type"]

    def filter_queryset(self, queryset):
        cleaned = self.form.cleaned_data
        ct = cleaned.get("content_type")
        oid = cleaned.get("object_id")

        # Apply every filter except the GFK pair the normal (independent) way.
        for name, value in cleaned.items():
            if name in ("content_type", "object_id"):
                continue
            queryset = self.filters[name].filter(queryset, value)

        # Coordinate the GFK pair into one link-aware lookup.
        if ct is not None and oid:
            from Tracker.services.core.documents import linked_document_ids
            queryset = queryset.filter(
                Q(content_type=ct, object_id=str(oid))
                | Q(id__in=linked_document_ids(ct, oid))
            )
        elif ct is not None:
            queryset = queryset.filter(content_type=ct)
        elif oid:
            queryset = queryset.filter(object_id=str(oid))

        return queryset


class TimeEntryFilter(django_filters.FilterSet):
    """TimeEntry list filters. `entry_type__in` takes repeated values (the client sends
    arrays as `?entry_type__in=SHIFT&entry_type__in=BREAK`) — the approval card reads
    attendance only."""
    entry_type__in = CharInFilter(field_name='entry_type', lookup_expr='in',
                                  widget=QueryArrayWidget())

    class Meta:
        model = TimeEntry
        fields = {
            'user': ['exact'],
            'entry_type': ['exact'],
            'work_order': ['exact'],
            'approved': ['exact'],
            # "My open entry" — the clock-state read the operator home needs.
            'end_time': ['isnull'],
            # The approval queue reads a pay period.
            'start_time': ['gte', 'lt'],
        }


class QuarantineDispositionFilter(django_filters.FilterSet):
    """Disposition list filters. `current_state__in` takes repeated values (the client
    sends arrays as `?current_state__in=OPEN&current_state__in=IN_PROGRESS`) — the
    unassigned queue asks for open ones on the server (round-3 #9)."""
    current_state__in = CharInFilter(field_name='current_state', lookup_expr='in',
                                     widget=QueryArrayWidget())
    # Several parts' dispositions in one request: the quarantine list asked once per row
    # (b7 timing 2026-12-02). Repeated values, like current_state__in.
    part__in = CharInFilter(field_name='part', lookup_expr='in', widget=QueryArrayWidget())

    class Meta:
        model = QuarantineDisposition
        fields = {
            **{k: ['exact'] for k in [
                "disposition_number", "current_state", "disposition_type", "resolution_completed",
                "resolution_completed_by", "part", "part__ERP_id", "part__part_type__name",
                "ncr", "ncr__batch_execution",
                "quality_reports__material_lot", "quality_reports__material_lot__supplier"]},
            'assigned_to': ['exact', 'isnull'],
        }
