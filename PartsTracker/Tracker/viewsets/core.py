# viewsets/core.py - Core infrastructure (Users, Companies, Auth, Approvals, Documents, Mixins)
import logging
import os
from typing import Any, Dict, List, Optional
import pandas as pd
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models, transaction
from django.http import HttpResponse, FileResponse, Http404
from django.views.decorators.clickjacking import xframe_options_exempt
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema_view, extend_schema, inline_serializer, OpenApiResponse, OpenApiParameter, OpenApiTypes
from rest_framework import viewsets, status, filters, serializers, parsers, permissions
from rest_framework.decorators import action
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ReadOnlyModelViewSet
from auditlog.models import LogEntry
from dj_rest_auth.views import UserDetailsView as BaseUserDetailsView

from Tracker.filters import UserFilter, DocumentFilter
from Tracker.permissions import TenantAccessPermission
from Tracker.models.core import User, Companies, UserInvitation, ApprovalTemplate, ApprovalRequest, ApprovalResponse, Documents, DocumentType
from Tracker.serializers.core import (
    UserSerializer, UserSelectSerializer, UserDetailSerializer,
    TenantAwareUserDetailsSerializer,
    CompanySerializer, UserInvitationSerializer,
    ContentTypeSerializer, AuditLogSerializer, RecordEditSerializer,
    ApprovalTemplateSerializer, ApprovalRequestSerializer, ApprovalResponseSerializer
)
from Tracker.serializers.dms import DocumentsSerializer, DocumentTypeSerializer
from Tracker.serializers.csv_import import BaseCSVImportSerializer, create_import_serializer_for_model
from Tracker.services.core.clock import tenant_today
from .base import TenantScopedMixin, NonTenantModelViewSet
from .mixins import CSVImportMixin, DataExportMixin, VersionHistoryMixin


# ===== BASE MIXINS =====

class ListMetadataMixin:
    """
    Mixin to expose search, filter, and ordering fields to the frontend.

    Adds a /metadata/ action that returns what fields are searchable,
    filterable, and sortable. This helps the frontend build dynamic
    search UIs with placeholder text like "Search by Work Order ID, Order Name..."

    Usage:
        class MyViewSet(ListMetadataMixin, viewsets.ModelViewSet):
            search_fields = ['name', 'description']
            ordering_fields = ['created_at', 'name']
            filterset_fields = ['status', 'category']

        GET /api/my-model/metadata/
        Returns:
        {
            "search_fields": ["name", "description"],
            "ordering_fields": ["created_at", "name"],
            "filterset_fields": ["status", "category"],
            "search_fields_display": ["Name", "Description"]
        }
    """

    @extend_schema(
        responses=inline_serializer(
            name='ListMetadataResponse',
            fields={
                'search_fields': serializers.ListField(child=serializers.CharField()),
                'search_fields_display': serializers.ListField(child=serializers.CharField()),
                'ordering_fields': serializers.ListField(child=serializers.CharField()),
                'ordering_fields_display': serializers.ListField(child=serializers.CharField()),
                'filterset_fields': serializers.ListField(child=serializers.CharField()),
                'filters': serializers.DictField(),
                'permissions': serializers.DictField(
                    child=serializers.CharField(), allow_null=True),
            }
        )
    )
    @action(detail=False, methods=['get'])
    def metadata(self, request):
        """Return searchable/filterable/orderable field information with filter options."""
        search_fields = getattr(self, 'search_fields', [])
        ordering_fields = getattr(self, 'ordering_fields', [])
        filterset_fields = getattr(self, 'filterset_fields', [])
        filterset_class = getattr(self, 'filterset_class', None)

        # Convert field names to human-readable display names
        def field_to_display(field: str) -> str:
            # Remove prefixes like ^ (startswith) or @ (search) or = (exact)
            clean = field.lstrip('^@=')
            # Handle related fields like 'related_order__name' -> 'Order Name'
            parts = clean.split('__')
            # Title case each part and join with space
            return ' '.join(part.replace('_', ' ').title() for part in parts)

        # Build filter metadata with choices/options
        filters = {}
        model = getattr(self, 'queryset', None)
        if model is not None:
            model = model.model
        elif hasattr(self, 'get_queryset'):
            try:
                qs = self.get_queryset()
                model = qs.model if qs is not None else None
            except Exception:
                model = None

        # Get filter fields from filterset_class if available
        filter_field_names = []
        if filterset_class:
            filter_field_names = list(filterset_class.base_filters.keys())
        elif isinstance(filterset_fields, list):
            filter_field_names = filterset_fields
        elif isinstance(filterset_fields, dict):
            filter_field_names = list(filterset_fields.keys())

        for field_name in filter_field_names:
            # Skip complex filters (date ranges, etc.)
            if '__' in field_name and field_name.split('__')[1] in ('gte', 'lte', 'gt', 'lt', 'in'):
                continue

            filter_info = {
                'name': field_name,
                'display': field_to_display(field_name),
                'type': 'text',  # default
                'choices': None,
            }

            # Try to get field info from model
            if model:
                try:
                    # Handle the base field name (strip lookup suffixes)
                    base_field_name = field_name.split('__')[0] if '__' in field_name else field_name
                    model_field = model._meta.get_field(base_field_name)
                    # A field named for people ("CAPA decision") says so itself; the
                    # field name title-cased lost acronyms ("Capa Decision").
                    if '__' not in field_name and getattr(model_field, 'verbose_name', None)                             and str(model_field.verbose_name) != base_field_name.replace('_', ' '):
                        filter_info['display'] = str(model_field.verbose_name)

                    # Check for choices
                    if hasattr(model_field, 'choices') and model_field.choices:
                        filter_info['type'] = 'choice'
                        filter_info['choices'] = [
                            {'value': choice[0], 'label': choice[1]}
                            for choice in model_field.choices
                        ]
                    # Check for boolean
                    elif model_field.get_internal_type() == 'BooleanField':
                        filter_info['type'] = 'boolean'
                        filter_info['choices'] = [
                            {'value': 'true', 'label': 'Yes'},
                            {'value': 'false', 'label': 'No'},
                        ]
                    # Check for FK - provide endpoint hint
                    elif model_field.get_internal_type() == 'ForeignKey':
                        filter_info['type'] = 'foreignkey'
                        related_model = model_field.related_model
                        filter_info['related_model'] = related_model._meta.model_name
                except Exception:
                    pass

            # Also check filterset_class for additional info
            if filterset_class and field_name in filterset_class.base_filters:
                filter_obj = filterset_class.base_filters[field_name]
                # BooleanFilter
                if filter_obj.__class__.__name__ == 'BooleanFilter':
                    filter_info['type'] = 'boolean'
                    filter_info['choices'] = [
                        {'value': 'true', 'label': 'Yes'},
                        {'value': 'false', 'label': 'No'},
                    ]

            filters[field_name] = filter_info

        return Response({
            'search_fields': search_fields,
            'search_fields_display': [field_to_display(f) for f in search_fields],
            'ordering_fields': ordering_fields,
            'ordering_fields_display': [field_to_display(f) for f in ordering_fields],
            'filterset_fields': filter_field_names,
            'filters': filters,
            # Permission codenames for THIS model, derived from the model itself so
            # they can't drift from what TenantModelPermissions actually enforces.
            # The list UI uses them to hide actions the user can't perform — the
            # enforcement is still server-side; this only stops offering buttons that
            # would 403. Null when the viewset exposes no model (metadata still works).
            'permissions': ({
                'add': f'add_{model._meta.model_name}',
                'change': f'change_{model._meta.model_name}',
                'delete': f'delete_{model._meta.model_name}',
                'view': f'view_{model._meta.model_name}',
            } if model is not None else None),
        })


def with_int_pk_schema(cls):
    """Decorator to add integer PK parameter to OpenAPI schema for detail endpoints"""
    return extend_schema_view(
        retrieve=extend_schema(parameters=[OpenApiParameter(name='id', type=int, location=OpenApiParameter.PATH)]),
        update=extend_schema(parameters=[OpenApiParameter(name='id', type=int, location=OpenApiParameter.PATH)]),
        partial_update=extend_schema(
            parameters=[OpenApiParameter(name='id', type=int, location=OpenApiParameter.PATH)]),
        destroy=extend_schema(parameters=[OpenApiParameter(name='id', type=int, location=OpenApiParameter.PATH)]), )(
        cls)


# ===== USER & COMPANY VIEWSETS =====

def _user_ids(values) -> list:
    """A request's user ids as integers (User's primary key), or a 400 — a non-numeric
    id reached the query and raised a 500."""
    from rest_framework.exceptions import ValidationError
    try:
        return [int(v) for v in (values or [])]
    except (TypeError, ValueError):
        raise ValidationError({'user_ids': 'User ids are whole numbers.'})


class SuspendOnDestroyMixin:
    """DELETE on a user endpoint suspends their membership in this tenant — it never
    deletes the account. Every writable viewset over User uses it (a lint checks).

    `User` isn't a soft-deleting SecureModel, so the default destroy deleted the row,
    and with it (CASCADE) their approval responses — signatures — the approvals they
    requested, their training records and CAPA task assignments, and their memberships
    of every OTHER tenant; a user with PROTECTed links (lots they received) errored
    instead. Suspension keeps every record they made and is reversible: reactivate them
    from User Management. The same checks as every other change to someone's access.
    """

    def perform_destroy(self, instance):
        from rest_framework.exceptions import PermissionDenied, ValidationError
        from Tracker.services.core.tenant_membership import (
            lockout_refusal, member_change_refusal, suspend_membership)
        if instance.id == self.request.user.id:
            raise ValidationError({"detail": "You can't remove your own access."})
        if self.tenant is None:
            raise ValidationError({"detail": "No tenant context to remove the user from."})
        refusal = member_change_refusal(self.request.user, instance, self.tenant)
        if refusal:
            raise PermissionDenied(refusal)
        lockout = lockout_refusal(self.tenant, without_users={instance.id})
        if lockout:
            raise ValidationError({"detail": lockout})
        suspend_membership(instance, self.tenant, by=self.request.user)


class EmployeeSelectViewSet(TenantScopedMixin, viewsets.ReadOnlyModelViewSet):
    """Select list for employees (the tenant's internal workforce)."""
    queryset = User.objects.all()
    serializer_class = UserSelectSerializer
    # A picker searches the server: a workforce past one page of names isn't all loaded.
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['first_name', 'last_name', 'email', 'username']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return User.objects.none()

        # The tenant's active MEMBERS (wherever homed; a suspended one isn't picked),
        # then its internal employees.
        # NOT is_staff — in this system is_staff marks platform/UQMES staff (only
        # a handful per tenant), so it wrongly collapsed the picker to one name.
        # The workforce is user_type='INTERNAL' (PORTAL = external customers).
        from Tracker.services.core.tenant_membership import active_member_q
        return (self.queryset.filter(active_member_q(self.tenant), user_type='INTERNAL', is_active=True)
                .distinct())


class CustomerViewSet(SuspendOnDestroyMixin, TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """Customer (non-staff user) management."""
    queryset = User.objects.all()
    serializer_class = UserDetailSerializer
    pagination_class = None

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return User.objects.none()

        # The tenant's members (wherever homed, suspended included so they can be
        # managed), then non-staff.
        from Tracker.services.core.tenant_membership import tenant_user_q
        return self.queryset.filter(tenant_user_q(self.tenant), is_staff=False).distinct()


@with_int_pk_schema
class UserViewSet(SuspendOnDestroyMixin, TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """Enhanced User ViewSet with comprehensive filtering, ordering, and search"""
    queryset = User.objects.all()  # Base queryset - filtered in get_queryset()
    serializer_class = UserSerializer
    pagination_class = LimitOffsetPagination
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = UserFilter
    ordering_fields = ['username', 'first_name', 'last_name', 'email', 'date_joined', 'is_active', 'is_staff']
    ordering = ['-date_joined']
    search_fields = ['username', 'first_name', 'last_name', 'email', 'parent_company__name']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return User.objects.none()

        # Not the mixin's home-tenant filter: a tenant's people are its MEMBERS, wherever
        # they're homed (each branch below scopes).
        qs = self.queryset.all().select_related('parent_company', 'tenant', 'job_role')

        user = self.request.user
        request_tenant = self.tenant  # From middleware
        from Tracker.services.core.tenant_membership import tenant_user_q

        # Platform staff (UQMES) see all users, optionally filtered by request tenant
        if user.is_staff or user.is_superuser:
            if request_tenant:
                return qs.filter(tenant_user_q(request_tenant))
            return qs

        # Roles in the request's tenant only: with none resolved, the home tenant's
        # roles (perhaps suspended there) say nothing.
        from Tracker.services.core.user import is_portal_user
        is_customer_only = is_portal_user(user)

        # Internal tenant users see all MEMBERS of the request tenant context.
        # Membership-based (not the home-tenant FK) so cross-tenant members
        # (e.g. consultants homed elsewhere) are visible and manageable here,
        # matching the access check. Suspended members are included so an admin
        # can still see and reactivate them.
        if request_tenant and not is_customer_only:
            return qs.filter(tenant_user_q(request_tenant))

        # Portal/Customer users see only users from their company, in this tenant
        if user.parent_company and request_tenant:
            return qs.filter(tenant_user_q(request_tenant), parent_company=user.parent_company)

        # No tenant and no company - can only see themselves
        return qs.filter(id=user.id)

    @extend_schema(
        responses={200: OpenApiResponse(response=dict, description="Debug info about current user's filtering context")}
    )
    @action(detail=False, methods=['get'], url_path='debug-filter')
    def debug_filter(self, request):
        """Debug endpoint to show what filtering is applied to the current user"""
        user = request.user
        request_tenant = self.tenant  # From middleware (header/subdomain)

        from Tracker.services.core.user import is_portal_user
        user_group_names = set()
        if request_tenant and hasattr(user, 'get_tenant_group_names'):
            user_group_names = user.get_tenant_group_names(request_tenant)

        is_customer_only = is_portal_user(user)

        # Which branch get_queryset takes; the count is get_queryset's own (membership).
        if user.is_staff or user.is_superuser:
            filter_mode = "staff_tenant_filtered" if request_tenant else "staff_all_users"
        elif request_tenant and not is_customer_only:
            filter_mode = "request_tenant_users"
        elif user.parent_company:
            filter_mode = "company_users"
        else:
            filter_mode = "self_only"
        queryset_count = self.get_queryset().count()

        return Response({
            "user_id": user.id,
            "email": user.email,
            "is_staff": user.is_staff,
            "is_superuser": user.is_superuser,
            # Request tenant (from middleware)
            "request_tenant_id": str(request_tenant.id) if request_tenant else None,
            "request_tenant_name": request_tenant.name if request_tenant else None,
            "request_tenant_source": getattr(request, 'tenant_source', None),
            # User's own tenant
            "user_tenant_id": str(user.tenant_id) if user.tenant_id else None,
            "user_tenant_name": user.tenant.name if user.tenant else None,
            # Company
            "parent_company_id": str(user.parent_company_id) if user.parent_company_id else None,
            "parent_company_name": user.parent_company.name if user.parent_company else None,
            # Groups (evaluated in tenant context)
            "tenant_group_names": list(user_group_names),
            "is_customer_only": is_customer_only,
            "filter_mode": filter_mode,
            "queryset_count": queryset_count,
        })


    @extend_schema(request=inline_serializer(name="BulkUserActivationInput", fields={
        "user_ids": serializers.ListField(child=serializers.IntegerField()), "is_active": serializers.BooleanField()}),
                   responses={
                       200: OpenApiResponse(response=dict, description="Bulk activation response")})
    @action(detail=False, methods=['post'], url_path='bulk-activate')
    def bulk_activate(self, request):
        """Bulk activate/deactivate users **within the current tenant**.

        Tenant-scoped: suspends/reactivates the user's TenantMembership in the
        request tenant rather than flipping the GLOBAL `User.is_active` (which
        is reserved for platform admins). A user suspended here loses access to
        this tenant only; their account and any other tenant memberships are
        untouched. Request/response shape is unchanged.
        """
        from Tracker.services.core.tenant_membership import (
            lockout_refusal, member_change_refusal, reactivate_membership, suspend_membership,
        )

        user_ids = _user_ids(request.data.get('user_ids', []))
        is_active = request.data.get('is_active', True)

        if not user_ids:
            return Response({"detail": "No user IDs provided"}, status=status.HTTP_400_BAD_REQUEST)

        tenant = self.tenant  # request tenant (middleware)
        if tenant is None:
            return Response(
                {"detail": "No tenant context for membership change"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Filter to only users accessible by the requesting user (membership-scoped).
        targets = [u for u in self.get_queryset().filter(id__in=user_ids) if u.id != request.user.id]
        refusals = [r for r in (member_change_refusal(request.user, u, tenant) for u in targets) if r]
        if refusals:
            return Response({"detail": refusals[0]}, status=status.HTTP_403_FORBIDDEN)
        lockout = not is_active and lockout_refusal(tenant, without_users={u.id for u in targets})
        if lockout:
            return Response({"detail": lockout}, status=status.HTTP_400_BAD_REQUEST)
        updated_count = 0
        for user in targets:
            if user.id == request.user.id:
                continue  # never let an admin suspend their own access
            if is_active:
                reactivate_membership(user, tenant)
            else:
                suspend_membership(user, tenant, by=request.user)
            updated_count += 1

        return Response(
            {"detail": f"Updated {updated_count} users", "updated_count": updated_count, "is_active": is_active})

    @extend_schema(request=inline_serializer(name="BulkCompanyAssignmentInput", fields={
        "user_ids": serializers.ListField(child=serializers.IntegerField()),
        "company_id": serializers.UUIDField(allow_null=True)}), responses={
        200: OpenApiResponse(response=dict, description="Bulk company assignment response")})
    @action(detail=False, methods=['post'], url_path='bulk-assign-company')
    def bulk_assign_company(self, request):
        """Bulk assign users to a company"""
        user_ids = _user_ids(request.data.get('user_ids', []))
        company_id = request.data.get('company_id')

        if not user_ids:
            return Response({"detail": "No user IDs provided"}, status=status.HTTP_400_BAD_REQUEST)

        # A company of THIS organisation (the .update() below skips User.save's check).
        company = None
        if company_id:
            if self.tenant is None:
                return Response({"detail": "No tenant context."}, status=status.HTTP_400_BAD_REQUEST)
            try:
                company = Companies.objects.for_user(self.request.user).get(id=company_id, tenant=self.tenant)
            except (Companies.DoesNotExist, ValueError, DjangoValidationError):
                return Response({"detail": "Company not found"}, status=status.HTTP_404_NOT_FOUND)

        # Filter to only users accessible by the requesting user
        queryset = self.get_queryset().filter(id__in=user_ids)
        from Tracker.services.core.user import company_refusal
        for target in queryset:
            refusal = company_refusal(target, company)
            if refusal:
                return Response({"detail": f"{target.email}: {refusal}"}, status=status.HTTP_400_BAD_REQUEST)
        updated_count = queryset.update(parent_company=company)

        return Response({"detail": f"Assigned {updated_count} users to {'company' if company else 'no company'}",
                         "updated_count": updated_count, "company_name": company.name if company else None})

    @extend_schema(responses={200: AuditLogSerializer(many=True)},
                   description="A person's access changes here: role grants and removals, "
                               "and membership changes (suspend / reinstate).")
    @action(detail=True, methods=['get'], url_path='access-history', pagination_class=None,
            filter_backends=[])
    def access_history(self, request, pk=None):
        """Roles live on UserRole and suspension on TenantMembership, so neither shows
        in the User record's own audit trail — a person's History read "No recorded
        changes" after a grant, a removal and a suspend (Administrator walk)."""
        from django.contrib.contenttypes.models import ContentType
        from django.db.models import Q
        from Tracker.models import TenantMembership, UserRole
        user = self.get_object()  # visibility of the person decides visibility of this
        ur_ct = ContentType.objects.get_for_model(UserRole)
        tm_ct = ContentType.objects.get_for_model(TenantMembership)
        uid = str(user.id)
        memberships = [str(pk) for pk in TenantMembership.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=self.tenant, user=user).values_list('id', flat=True)]
        about_them = (Q(content_type=ur_ct, changes__user__0=uid)
                      | Q(content_type=ur_ct, changes__user__1=uid)
                      | Q(content_type=tm_ct, object_pk__in=memberships))
        # Changes made with no actor — the deploy-time permission sync, an import, a
        # command — are this tenant's when the membership is this tenant's, or the role's
        # group is (a person can hold roles in several tenants; UserRole reaches its
        # tenant through its group). Hidden before, like every system change on a
        # record (walk 2026-12-02).
        from Tracker.models import TenantGroup
        group_ids = [str(g) for g in TenantGroup.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=self.tenant).values_list('id', flat=True)]
        system = Q(actor__isnull=True) & (
            Q(content_type=tm_ct, object_pk__in=memberships)
            | (Q(content_type=ur_ct)
               & (Q(changes__group__0__in=group_ids) | Q(changes__group__1__in=group_ids))
               & (Q(changes__user__0=uid) | Q(changes__user__1=uid))))
        from Tracker.services.core.audit_visibility import tenant_entries_q
        entries = (LogEntry.objects.filter((tenant_entries_q(self.tenant) & about_them) | system)
                   .select_related('actor').order_by('-timestamp')[:200])
        return Response(AuditLogSerializer(entries, many=True).data)

    @extend_schema(
        responses={200: inline_serializer(name="UninvitedUsers", fields={
            "count": serializers.IntegerField(),
            "emails": serializers.ListField(child=serializers.EmailField()),
        })},
        description=("Users never invited and never signed in — those a migration workbook "
                     "loaded ahead of go-live."))
    @action(detail=False, methods=['get'], url_path='uninvited', pagination_class=None,
            filter_backends=[])
    def uninvited(self, request):
        from Tracker.services.core.user_reconcile import uninvited_users
        emails = list(uninvited_users(self.tenant).values_list('email', flat=True))
        return Response({"count": len(emails), "emails": emails})

    @extend_schema(
        request=None,
        responses={200: inline_serializer(name="InviteUninvitedResult", fields={
            "invited": serializers.IntegerField()})},
        description="Invite every user who has never been invited (go-live, after a migration load).")
    @action(detail=False, methods=['post'], url_path='invite-uninvited')
    def invite_uninvited(self, request):
        from Tracker.services.core.user_reconcile import invite_uninvited
        return Response({"invited": invite_uninvited(self.tenant, acting_user=request.user)})

    @extend_schema(
        request=inline_serializer(name="SendInvitationInput", fields={
            "user_id": serializers.IntegerField(),
            "valid_days": serializers.IntegerField(required=False, min_value=1, max_value=30,
                                                   help_text="How many days the link works (default 7)."),
        }),
        responses={201: inline_serializer(name="SendInvitationResponse", fields={
            "detail": serializers.CharField(),
            "invitation_id": serializers.IntegerField(),
            "user_email": serializers.EmailField(),
            "expires_at": serializers.DateTimeField(),
            "invitation_url": serializers.CharField(),
            "email_sent": serializers.BooleanField(),
        })})
    @action(detail=False, methods=['post'], url_path='send-invitation')
    def send_invitation(self, request):
        """Send invitation email to a user"""
        from datetime import timedelta
        from Tracker.models import UserInvitation

        user_id = request.data.get('user_id')

        if not user_id:
            return Response({"detail": "user_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        # The target through this viewset's own (tenant-scoped) users, as reset-link does —
        # a bare User lookup reached every tenant's accounts, and the link it returns sets
        # the account's password (security hotfix 12/17).
        try:
            user_to_invite = self.get_queryset().filter(id=int(user_id)).first()
        except (TypeError, ValueError):
            user_to_invite = None
        if user_to_invite is None:
            return Response({"detail": "User not found"}, status=status.HTTP_404_NOT_FOUND)

        # An invitation sets up an account; one already in use gets a reset link instead
        # (an invitation would set a new password on a working account).
        from Tracker.services.core.sign_in import (
            create_invitation, invitation_link_refusal, invitation_url, is_set_up,
        )
        refusal = invitation_link_refusal(user_to_invite, issuer=request.user, tenant=self.tenant)
        if refusal:
            return Response({"detail": refusal}, status=status.HTTP_403_FORBIDDEN)
        if is_set_up(user_to_invite):
            return Response({"detail": "This account is already set up — create a reset link for it instead.",
                             "code": "already_set_up"}, status=status.HTTP_400_BAD_REQUEST)

        # Check if user already has a pending invitation
        # Only a link that would work when used is handed back; a dead one (its issuer
        # gone, say) is replaced by the new one below.
        from Tracker.services.core.sign_in import live_pending_invitation
        existing_invitation = live_pending_invitation(user_to_invite)

        if existing_invitation:
            # Return the live link so an admin can copy it instead of hitting a
            # dead end — onboarding must work even when email delivery is off.
            return Response(
                {"detail": "User already has a pending invitation",
                 "invitation_id": existing_invitation.id,
                 "expires_at": existing_invitation.expires_at,
                 "invitation_url": f"{settings.FRONTEND_URL}/signup?token={existing_invitation.token}"},
                status=status.HTTP_400_BAD_REQUEST)

        from Tracker.services.core.sign_in import link_days
        try:
            days = link_days(request.data.get('valid_days'))
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        invitation = create_invitation(user_to_invite, invited_by=request.user, days=days)

        # Send invitation email — best-effort. The invitation row + copyable
        # link below are the source of truth; onboarding must not depend on a
        # working mail path (a misconfigured/disabled backend must not 500).
        # Email off on this deployment (settings.EMAIL_ENABLED): the link is the invitation.
        email_sent = bool(settings.EMAIL_ENABLED)
        if email_sent:
            try:
                from Tracker.email_notifications import send_invitation_email
                send_invitation_email(invitation.id, immediate=True)
            except Exception:  # noqa: BLE001 - surface link regardless of mail health
                email_sent = False
                logging.getLogger(__name__).warning(
                    "Invitation email dispatch failed for invitation %s; returning link only",
                    invitation.id, exc_info=True,
                )

        detail = ("Invitation sent successfully" if email_sent
                  else "Invitation created — give them the link."
                  if not settings.EMAIL_ENABLED
                  else "Invitation created - email could not be sent, share the link directly")
        return Response({"detail": detail, "invitation_id": invitation.id,
                         "user_email": user_to_invite.email, "expires_at": invitation.expires_at,
                         "invitation_url": invitation_url(invitation),
                         "email_sent": email_sent},
                        status=status.HTTP_201_CREATED)

    @extend_schema(
        request=inline_serializer(name="ResetLinkInput", fields={
            "valid_days": serializers.IntegerField(required=False, min_value=1, max_value=30,
                                                   help_text="How many days the link works (default 7)."),
        }),
        responses={200: inline_serializer(name="ResetLinkResponse", fields={
            "reset_url": serializers.CharField(),
            "expires_at": serializers.DateTimeField(),
        }), 400: OpenApiTypes.OBJECT},
        description="A password reset link to hand to the person — the same link the forgot-password "
                    "email carries, valid once, for the days chosen (1–30, default 7). Only by someone who manages users "
                    "(add_user) in the person's HOME organisation; never for yourself; only for an account that's set up.")
    @action(detail=True, methods=['post'], url_path='reset-link')
    def reset_link(self, request, pk=None):
        from Tracker.services.core.sign_in import link_days, reset_link, reset_link_refusal
        from Tracker.throttling import get_client_ip
        target = self.get_object()
        refusal = reset_link_refusal(target, issuer=request.user, tenant=self.tenant)
        if refusal:
            return Response({"detail": refusal}, status=status.HTTP_400_BAD_REQUEST)
        try:
            days = link_days(request.data.get('valid_days'))
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(reset_link(target, issuer=request.user, days=days,
                                   remote_addr=get_client_ip(request)))

    @extend_schema(
        request=inline_serializer(
            name="BulkReconcileUsersRequest",
            fields={
                # Item shape from user_reconcile.reconcile_user_row: only
                # `email` is load-bearing; the rest are optional columns a
                # workbook may or may not carry. `groups` is accepted as an
                # alias for `group`.
                "rows": serializers.ListField(
                    child=inline_serializer(
                        name="BulkReconcileRow",
                        fields={
                            "email": serializers.EmailField(),
                            "first_name": serializers.CharField(required=False, allow_blank=True),
                            "last_name": serializers.CharField(required=False, allow_blank=True),
                            "group": serializers.CharField(required=False, allow_blank=True),
                            "groups": serializers.CharField(required=False, allow_blank=True),
                            "status": serializers.CharField(required=False, allow_blank=True),
                            "message": serializers.CharField(required=False, allow_blank=True),
                        },
                    ),
                    help_text=(
                        "List of row dicts: "
                        "{email, first_name, last_name, group, status, message}. "
                        "Either `rows` (this field) or a `file` upload must be provided."
                    ),
                    required=False,
                ),
            },
        ),
        responses={
            207: inline_serializer(
                name="BulkReconcileUsersResponse",
                fields={
                    "summary": inline_serializer(
                        name="BulkReconcileSummary",
                        fields={
                            "total": serializers.IntegerField(),
                            "created": serializers.IntegerField(),
                            "updated": serializers.IntegerField(),
                            "unchanged": serializers.IntegerField(),
                            "errors": serializers.IntegerField(),
                        },
                    ),
                    # Per-row outcome. Only `row` and `outcome` are always
                    # present -- the rest depend on which branch
                    # reconcile_user_row took, so everything else is optional:
                    #   created   -> user_id, invitation_id, invitation_url, warnings
                    #   updated   -> user_id, changes, warnings
                    #   unchanged -> user_id, warnings
                    #   error     -> error
                    # invitation_url in particular is the copyable signup link
                    # the roster UI offers when email delivery is off.
                    "results": serializers.ListField(
                        child=inline_serializer(
                            name="BulkReconcileResultRow",
                            fields={
                                "row": serializers.IntegerField(),
                                "outcome": serializers.ChoiceField(
                                    choices=["created", "updated", "unchanged", "error"],
                                ),
                                "user_id": serializers.CharField(required=False),
                                "invitation_id": serializers.CharField(required=False),
                                "invitation_url": serializers.CharField(required=False),
                                "changes": serializers.ListField(
                                    child=serializers.CharField(), required=False,
                                ),
                                "warnings": serializers.ListField(
                                    child=serializers.CharField(), required=False,
                                ),
                                "error": serializers.CharField(required=False),
                            },
                        ),
                    ),
                },
            ),
            # The async arm, over the 25-row sync threshold. It was undeclared,
            # so the generated client knew only the 207 shape.
            202: inline_serializer(
                name="BulkReconcileUsersQueued",
                fields={
                    "task_id": serializers.CharField(),
                    "status": serializers.CharField(),
                    "total_rows": serializers.IntegerField(),
                    "message": serializers.CharField(),
                },
            ),
            400: {"description": "Bad request (no rows, bad file)"},
        },
        description=(
            "Reconcile the tenant's user roster to match a list of row "
            "descriptors. State-based: each row describes a desired user; "
            "missing emails are created + invited, existing emails are "
            "updated to match. Accepts either inline `rows` in JSON, or "
            "a CSV/Excel file upload via multipart form-data."
        ),
        tags=["Users"],
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="bulk-reconcile",
        parser_classes=[parsers.MultiPartParser, parsers.JSONParser],
    )
    def bulk_reconcile(self, request):
        """Bulk-reconcile tenant users from either inline rows or a workbook.

        See `Tracker.services.core.user_reconcile.reconcile_user_row` for
        per-row semantics. Sync if < 25 rows, otherwise the response
        includes a Celery task id to poll via `bulk-reconcile-status`.
        """
        from Tracker.services.core.user_reconcile import reconcile_user_row
        from Tracker.services.csv_utils import parse_file

        # Resolve tenant scope. Bulk-roster operations are admin-shaped;
        # the request must be tied to a specific tenant context.
        tenant = self.tenant
        if tenant is None:
            return Response(
                {"detail": "No tenant context. Cannot reconcile."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Collect rows from either a file upload or inline JSON.
        rows: Optional[List[Dict[str, Any]]] = None
        uploaded = request.FILES.get("file")
        if uploaded is not None:
            try:
                rows, _headers = parse_file(uploaded, uploaded.name)
            except ValueError as e:
                return Response(
                    {"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST,
                )
            except Exception as e:  # noqa: BLE001
                return Response(
                    {"detail": f"Error reading file: {e}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            inline = request.data.get("rows")
            if isinstance(inline, list):
                rows = inline

        if not rows:
            return Response(
                {"detail": "Provide a 'file' upload or non-empty 'rows' list."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Inline rows skip parse_file's limit, so apply it here too.
        from Tracker.services.csv_utils import MAX_UPLOAD_ROWS
        if len(rows) > MAX_UPLOAD_ROWS:
            return Response(
                {"detail": f"{len(rows)} rows is more than one reconcile takes "
                           f"({MAX_UPLOAD_ROWS}). Split it into smaller batches."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Threshold: synchronous below 25, async above. Matches the
        # existing CSVImportMixin pattern so behavior is consistent.
        SYNC_LIMIT = 25
        if len(rows) >= SYNC_LIMIT:
            from uuid import uuid4
            from Tracker.services.core.task_owner import record_task_owner
            from Tracker.tasks import bulk_reconcile_users_task
            task_id = str(uuid4())
            record_task_owner(task_id, tenant=tenant, user=request.user)
            transaction.on_commit(lambda: bulk_reconcile_users_task.apply_async(
                kwargs={
                    "rows": rows,
                    "tenant_id": str(tenant.id),
                    "acting_user_id": request.user.id,
                },
                task_id=task_id,
            ))
            return Response(
                {
                    "task_id": task_id,
                    "status": "queued",
                    "total_rows": len(rows),
                    "message": (
                        f"Reconcile queued. Poll "
                        f"/api/User/bulk-reconcile-status/{task_id}/ for progress."
                    ),
                },
                status=status.HTTP_202_ACCEPTED,
            )

        # Synchronous path
        results: List[Dict[str, Any]] = []
        for i, row in enumerate(rows, start=1):
            res = reconcile_user_row(
                row=row, tenant=tenant, acting_user=request.user,
            )
            res["row"] = i
            results.append(res)

        summary = {
            "total": len(results),
            "created": sum(1 for r in results if r.get("outcome") == "created"),
            "updated": sum(1 for r in results if r.get("outcome") == "updated"),
            "unchanged": sum(1 for r in results if r.get("outcome") == "unchanged"),
            "errors": sum(1 for r in results if r.get("outcome") == "error"),
        }
        return Response(
            {"summary": summary, "results": results},
            status=status.HTTP_207_MULTI_STATUS,
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="populate",
                location=OpenApiParameter.QUERY,
                type=bool,
                required=False,
                description=(
                    "If true, pre-fill the Data sheet with the tenant's "
                    "current users (snapshot-and-edit workflow). Default "
                    "false returns an empty template (add-new-users workflow)."
                ),
            ),
        ],
        responses={200: {"type": "string", "format": "binary", "description": "XLSX workbook"}},
        description=(
            "Download a multi-sheet Excel template for bulk-reconcile. "
            "Sheets: Data (editable rows - parsed on import), Instructions, "
            "Groups (tenant-scoped names - drives Group dropdown), Statuses "
            "(Active/Inactive - drives Status dropdown). Pass populate=true "
            "to pre-fill the Data sheet with current users."
        ),
        tags=["Users"],
    )
    @action(detail=False, methods=["get"], url_path="bulk-reconcile-template")
    def bulk_reconcile_template(self, request):
        """Return the Excel workbook template populated with this tenant's groups,
        optionally pre-filled with the current user roster."""
        from Tracker.services.core.user_reconcile import build_user_reconcile_template

        tenant = self.tenant
        if tenant is None:
            return Response(
                {"detail": "No tenant context."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # `?populate=true` produces the snapshot-and-edit workbook. Anything
        # else (including absent / "false" / "0") returns the empty template.
        populate_raw = str(request.query_params.get("populate", "")).strip().lower()
        populate = populate_raw in ("1", "true", "yes", "y")

        content = build_user_reconcile_template(tenant, populate=populate)
        response = HttpResponse(
            content,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        filename = (
            "bulk_user_reconcile_current.xlsx" if populate
            else "bulk_user_reconcile_template.xlsx"
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="template_format",
                location=OpenApiParameter.PATH,
                type=str,
                enum=["csv", "xlsx"],
                description="xlsx returns the full reconcile workbook; csv returns the header row only.",
                required=True,
            ),
            OpenApiParameter(
                name="populate",
                location=OpenApiParameter.QUERY,
                type=bool,
                description="xlsx only: pre-fill with the current roster (snapshot-and-edit).",
                required=False,
            ),
        ],
        responses={200: {"type": "string", "format": "binary", "description": "XLSX workbook or CSV header row"}},
        description=(
            "Import template for users. The shared data-import components call "
            "/import-template/<csv|xlsx>/ on every model; most viewsets get it from "
            "CSVImportMixin, which UserViewSet deliberately does not inherit -- users "
            "are imported through bulk-reconcile (desired-state by email, with "
            "invitations and group reconciliation) rather than blind CSV row insertion. "
            "This action serves the same URL from the reconcile template so those "
            "components work without exposing a second, weaker user-import path."
        ),
        tags=["Users"],
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"import-template/(?P<template_format>csv|xlsx)",
    )
    def import_template(self, request, template_format: str):
        """Serve the bulk-reconcile template under the generic import-template URL."""
        import csv as _csv
        from Tracker.services.core.user_reconcile import (
            TEMPLATE_COLUMNS,
            build_user_reconcile_template,
        )

        tenant = self.tenant
        if tenant is None:
            return Response(
                {"detail": "No tenant context."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if template_format == "xlsx":
            populate = str(request.query_params.get("populate", "")).strip().lower() in (
                "1", "true", "yes", "y",
            )
            content = build_user_reconcile_template(tenant, populate=populate)
            response = HttpResponse(
                content,
                content_type=(
                    "application/vnd.openxmlformats-officedocument"
                    ".spreadsheetml.sheet"
                ),
            )
            filename = (
                "bulk_user_reconcile_current.xlsx" if populate
                else "bulk_user_reconcile_template.xlsx"
            )
        else:
            # CSV carries headers only. The xlsx template's value is its reference
            # sheets and dropdowns (tenant groups, statuses), none of which survive
            # a flat file -- so the columns come from the same TEMPLATE_COLUMNS the
            # importer consumes, keeping the two in step by construction.
            response = HttpResponse(content_type="text/csv")
            _csv.writer(response).writerow([c["label"] for c in TEMPLATE_COLUMNS])
            filename = "bulk_user_reconcile_template.csv"

        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="task_id",
                location=OpenApiParameter.PATH,
                type=str,
                description="Celery task ID from a queued bulk-reconcile",
                required=True,
            ),
        ],
        # `response=dict` generated a bare passthrough object, so the client
        # learned nothing and the caller hand-wrote the shape in zod. Declared
        # properly: a Celery envelope whose optional arms depend on `status`.
        # `result` stays a DictField deliberately — it carries the finished
        # job's {summary, results}, which the 207 arm already declares, and a
        # second copy here would be one more thing to keep in step.
        responses={200: inline_serializer(
            name="BulkReconcileStatusResponse",
            fields={
                "task_id": serializers.CharField(),
                "status": serializers.CharField(
                    help_text="Celery state: PENDING / PROGRESS / SUCCESS / FAILURE."),
                "progress": inline_serializer(
                    name="BulkReconcileStatusProgress",
                    fields={
                        "current": serializers.IntegerField(),
                        "total": serializers.IntegerField(),
                        "percent": serializers.IntegerField(),
                    },
                    required=False,
                ),
                "result": serializers.DictField(required=False),
                "error": serializers.CharField(required=False),
            },
        )},
        tags=["Users"],
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"bulk-reconcile-status/(?P<task_id>[^/.]+)",
    )
    def bulk_reconcile_status(self, request, task_id=None):
        """Poll a queued bulk reconcile job — only its own starter, in this tenant
        (task_owner)."""
        from celery.result import AsyncResult
        from Tracker.services.core.task_owner import is_task_owner
        if not is_task_owner(task_id, tenant=self.tenant, user=request.user):
            return Response({"detail": "Job not found."}, status=status.HTTP_404_NOT_FOUND)

        result = AsyncResult(task_id)
        from Tracker.services.core.task_progress import job_status
        job_state, progress = job_status(task_id, result)
        payload: Dict[str, Any] = {"task_id": task_id, "status": job_state}
        if job_state == "PROGRESS":
            payload["progress"] = progress or {}
        elif result.status == "SUCCESS":
            payload["result"] = result.result
        elif result.status == "FAILURE":
            payload["error"] = str(result.result) if result.result else "Unknown error"
        elif result.status == "PENDING":
            payload["progress"] = {"current": 0, "total": 0, "percent": 0}
        return Response(payload)


class VersionedLikeTheAPIImport(BaseCSVImportSerializer):
    """An import that edits a row the way the API serializer's `update()` does, for
    serializers that route through `apply_versioned_update`: a change to a content field
    makes a new version, a change limited to the serializer's `_NON_VERSIONING_FIELDS`
    (archive, operational status, commercial defaults) is saved in place.

    `Meta.update_via_new_version` is all-or-nothing, so it would version a status flip
    the API saves in place. Used by Companies, Equipments and EquipmentType.
    """

    def update_instance(self, instance, data):
        from Tracker.services.core.versioning import apply_versioned_update
        non_versioning = getattr(self.api_serializer_class, '_NON_VERSIONING_FIELDS',
                                 frozenset({'archived'}))
        return apply_versioned_update(
            instance, data,
            non_versioning_fields=non_versioning,
            default_update=super().update_instance,
            version_kwargs={'user': self.user,
                            'change_description': "Imported from a spreadsheet"})


class CompanyImport(VersionedLikeTheAPIImport):
    """A sheet row is a company the way the API's are: a customer, a supplier or both,
    said on the row (user ruling 2026-12-03) — a new row must name its type, and an
    edit may not leave a company with neither."""

    def _refuse_no_type(self, customer, supplier):
        from Tracker.serializers.core import COMPANY_TYPE_REQUIRED
        if not (customer or supplier):
            raise serializers.ValidationError({'is_customer': COMPANY_TYPE_REQUIRED})

    def create_instance(self, data):
        if 'is_customer' not in data and 'is_supplier' not in data:
            self._refuse_no_type(False, False)
        self._refuse_no_type(data.get('is_customer', False), data.get('is_supplier', False))
        return super().create_instance(data)

    def update_instance(self, instance, data):
        self._refuse_no_type(data.get('is_customer', instance.is_customer),
                             data.get('is_supplier', instance.is_supplier))
        return super().update_instance(instance, data)


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter(
    name='supplying', type=bool, required=False,
    description="true: only companies that supply something (a lot, a qualification, or outside processing).")]))
class CompanyViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                     viewsets.ModelViewSet):
    """Company management - scoped to tenant and user permissions."""
    queryset = Companies.unscoped.all()
    serializer_class = CompanySerializer
    # A row is matched on its name. Content edits version, as the API's do.
    csv_import_serializer = create_import_serializer_for_model(
        Companies, lookup_fields=['id', 'name'], base=CompanyImport)
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ["name", "is_customer", "is_supplier"]
    search_fields = ["name"]
    ordering_fields = ["created_at", "updated_at", "name"]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Companies.objects.none()

        # Apply tenant scoping first, then user-level filtering
        qs = super().get_queryset()
        # ?supplying=true — companies that actually supply something: a lot, a
        # qualification, or outside processing. is_supplier defaults to true, so it named
        # every customer and the tenant's own company as a supplier on the scorecard.
        if self.request.query_params.get('supplying') == 'true':
            from django.db.models import Exists, OuterRef, Q
            from Tracker.models import MaterialLot
            # A lot counts as supply only when we bought it (MaterialLot bought()).
            bought = MaterialLot.objects.bought().filter(  # tenant-safe: correlated to a scoped company
                supplier=OuterRef('pk'))
            qs = qs.filter(Q(Exists(bought)) | Q(qualifications__isnull=False)
                           | Q(outside_process_shipments__isnull=False)).distinct()
        return qs

    @extend_schema(responses={200: inline_serializer(name="SupplierScorecard", fields={
        "supplier_id": serializers.CharField(),
        "lots_received": serializers.IntegerField(),
        "lots_accepted": serializers.IntegerField(),
        "lots_rejected": serializers.IntegerField(),
        "lots_inspected": serializers.IntegerField(),
        "reject_rate": serializers.FloatField(),
        "coc_compliance": serializers.FloatField(),
        "on_time_rate": serializers.FloatField(allow_null=True),
        "promised_lots": serializers.IntegerField(),
        "open_scar_count": serializers.IntegerField(),
        "rating": serializers.CharField(allow_null=True),
        "rating_reason": serializers.CharField(),
        # Recommend-only standing review (never auto-transitions; a human confirms
        # via the qualification lifecycle). Surfaced as a badge on the scorecard.
        "recommended_action": serializers.CharField(),  # NONE | REVIEW_CONDITIONAL | REVIEW_SUSPEND | REVIEW_RESTORE
        "recommendation_reason": serializers.CharField(),
    })}, description="Supplier quality scorecard - receiving acceptance/reject rates, "
                     "CoC compliance, on-time delivery, open SCAR count, and the "
                     "recommend-only standing review.")
    @action(detail=True, methods=['get'])
    def scorecard(self, request, pk=None):
        from Tracker.services.qms.supplier_scorecard import compute_supplier_scorecard
        from Tracker.services.qms.supplier_standing import evaluate_supplier_standing
        supplier = self.get_object()
        rec = evaluate_supplier_standing(supplier)
        return Response({
            **compute_supplier_scorecard(supplier).__dict__,
            "recommended_action": rec.recommended_action,
            "recommendation_reason": rec.reason,
        })


class UserDetailsView(BaseUserDetailsView):
    """User details with staff flags + tenant-scoped groups.

    Fields are declared on the serializer (not injected post-hoc into
    `response.data`) so drf-spectacular emits them and the generated
    frontend client's response validation lets them through.
    """
    serializer_class = TenantAwareUserDetailsSerializer


class UserInvitationViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing user invitations.

    Provides endpoints for:
    - Listing invitations (staff only)
    - Validating invitation tokens (public)
    - Accepting invitations (public)
    - Resending invitations (staff only)
    """
    queryset = UserInvitation.objects.all()
    serializer_class = UserInvitationSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['user', 'invited_by', 'accepted_at']
    ordering_fields = ['sent_at', 'expires_at', 'accepted_at']
    ordering = ['-sent_at']
    pagination_class = LimitOffsetPagination

    def create(self, request, *args, **kwargs):
        """Invitations are made by sending one (User Management, the users sheet), never
        posted here: every field is read-only, so a POST hit the database's constraint."""
        from rest_framework.exceptions import MethodNotAllowed
        raise MethodNotAllowed('POST', detail="Send an invitation from User Management.")

    def get_queryset(self):
        """Internal tenant users can see invitations within their tenant"""
        if getattr(self, 'swagger_fake_view', False):
            return UserInvitation.objects.none()

        user = self.request.user
        if not user:
            return UserInvitation.objects.none()

        # UserInvitation has no tenant of its own: it belongs to its user's tenant. Only
        # the request tenant's users' invitations — staff included — never every tenant's
        # (security hotfix 12/17: any staff user listed, edited and deleted them all).
        from Tracker.services.core.tenant_membership import tenant_user_q
        request_tenant = self.tenant
        qs = (UserInvitation.objects.select_related('user', 'invited_by')
              .filter(tenant_user_q(request_tenant, 'user__')))
        # Changing or deleting an invitation is the person's HOME organisation's (it sets
        # their password); a visited one only sees it.
        if self.action in ('update', 'partial_update', 'destroy'):
            qs = qs.filter(user__tenant=request_tenant)

        if user.is_staff or user.is_superuser:
            return qs

        from Tracker.services.core.user import is_portal_user
        return qs.none() if is_portal_user(user) else qs

    def get_permissions(self):
        """Unauthenticated access for the two token actions (the signup page); every
        other action the full stack — tenant access and the model permissions
        (add/change/delete_userinvitation). It returned IsAuthenticated alone, so none
        of them was ever checked (security hotfix 12/17)."""
        from rest_framework.permissions import AllowAny

        if self.action in ['validate_token', 'accept_invitation']:
            return [AllowAny()]
        return super().get_permissions()

    @extend_schema(request=inline_serializer(name="ValidateTokenInput", fields={"token": serializers.CharField()}),
                   responses={200: inline_serializer(name="ValidateTokenResponse",
                                                     fields={"valid": serializers.BooleanField(),
                                                             "user_email": serializers.EmailField(),
                                                             "expires_at": serializers.DateTimeField(),
                                                             "expired": serializers.BooleanField(),
                                                             "detail": serializers.CharField(
                                                                 allow_null=True,
                                                                 help_text="Why the link can't be used "
                                                                           "(null when it can).")})})
    @action(detail=False, methods=['post'], url_path='validate-token')
    def validate_token(self, request):
        """Validate an invitation token (public endpoint): the signup page asks when it
        opens, and a link that can't be used says why in place of the form."""
        from Tracker.services.core.sign_in import invitation_refusal
        token = request.data.get('token')

        if not token:
            return Response({"detail": "Token is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            invitation = UserInvitation.objects.select_related('user').get(token=token)
            refusal = invitation_refusal(invitation)

            return Response({"valid": refusal is None, "user_email": invitation.user.email,
                             "user_first_name": invitation.user.first_name, "user_last_name": invitation.user.last_name,
                             "expires_at": invitation.expires_at, "expired": invitation.is_expired(),
                             "already_accepted": invitation.accepted_at is not None,
                             "detail": refusal})
        except UserInvitation.DoesNotExist:
            from Tracker.services.core.sign_in import INVITE_INVALID
            return Response({"valid": False, "detail": INVITE_INVALID}, status=status.HTTP_404_NOT_FOUND)

    @extend_schema(request=inline_serializer(name="AcceptInvitationInput", fields={"token": serializers.CharField(),
                                                                                   "password": serializers.CharField(
                                                                                       write_only=True),
                                                                                   "opt_in_notifications": serializers.BooleanField(
                                                                                       default=False)}), responses={
        200: inline_serializer(name="AcceptInvitationResponse",
                               fields={"detail": serializers.CharField(), "user_id": serializers.IntegerField()})})
    @action(detail=False, methods=['post'], url_path='accept')
    def accept_invitation(self, request):
        """Accept an invitation and set up user account (public endpoint)"""
        from datetime import timedelta

        token = request.data.get('token')
        password = request.data.get('password')
        opt_in_notifications = request.data.get('opt_in_notifications', False)

        if not token or not password:
            return Response({"detail": "Token and password are required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            invitation = UserInvitation.objects.select_related('user').get(token=token)
        except UserInvitation.DoesNotExist:
            from Tracker.services.core.sign_in import INVITE_INVALID
            return Response({"detail": INVITE_INVALID}, status=status.HTTP_404_NOT_FOUND)

        # Accepted, replaced, expired — or the account is set up already: an invitation sets
        # an account up once, never a new password on one in use (services/core/sign_in).
        from Tracker.services.core.sign_in import ALREADY_SET_UP, cancel_pending_invitations, invitation_refusal
        refusal = invitation_refusal(invitation)
        if refusal:
            body = {"detail": refusal}
            if refusal == ALREADY_SET_UP:
                body["code"] = "already_set_up"
            return Response(body, status=status.HTTP_400_BAD_REQUEST)
        user = invitation.user

        # The same password rules as a reset (AUTH_PASSWORD_VALIDATORS).
        from Tracker.services.core.user import password_problems
        problems = password_problems(password, user=user)
        if problems:
            return Response({"password": problems}, status=status.HTTP_400_BAD_REQUEST)

        # Set the password only. Accepting never switches an account on: one switched off
        # was refused above (invitation_refusal), as at issue.
        user.set_password(password)
        user.save()

        # Mark invitation as accepted with metadata
        invitation.accepted_at = timezone.now()
        invitation.accepted_ip_address = self.get_client_ip(request)
        invitation.accepted_user_agent = request.META.get('HTTP_USER_AGENT', '')
        invitation.save()
        # This link set the account up: every other link for it is dead.
        cancel_pending_invitations(user, keep=invitation)

        # If the invitee checked the "weekly order updates" opt-in box on
        # the activation form, create a personal NotificationSchedule for
        # them. This is an explicit user choice, not a silent default —
        # `opt_in_notifications=False` (unchecked) creates nothing, and the
        # user can always set up / change cadence from /profile.
        # The summary is of the person's own company's orders (forced_customer_id reads
        # parent_company), so it's created only for someone who has one — without it
        # every fire failed its params and sent nothing.
        if opt_in_notifications and user.tenant_id and user.parent_company_id:
            from datetime import time
            from Tracker.models import NotificationSchedule
            from Tracker.utils.tenant_context import tenant_context
            with tenant_context(user.tenant_id):
                NotificationSchedule.objects.create(
                    tenant=user.tenant,
                    owner_user=user,
                    scope_kind='personal',
                    name='Weekly orders summary',
                    description=(
                        'Opted in during account activation. Edit cadence or '
                        'turn off any time at /profile/notifications.'
                    ),
                    enabled=True,
                    provider_kind='customer_active_orders',
                    provider_params={},
                    cadence='weekly',
                    day_of_week=4,           # Friday — matches the legacy default
                    time_of_day=time(15, 0),  # 3pm UTC — matches the legacy default
                    timezone='UTC',
                    channels=['email'],
                )

        return Response({"detail": "Account activated successfully", "user_id": user.id, "email": user.email},
                        status=status.HTTP_200_OK)

    @extend_schema(
        request=inline_serializer(name="ResendInvitationInput", fields={
            "invitation_id": serializers.IntegerField(required=False),
            "user_id": serializers.IntegerField(required=False,
                                                help_text="Instead of invitation_id: the person's latest invitation."),
            "valid_days": serializers.IntegerField(required=False, min_value=1, max_value=30,
                                                   help_text="How many days the new link works (default 7)."),
        }),
        responses={200: inline_serializer(name="ResendInvitationResponse", fields={
            "detail": serializers.CharField(),
            "invitation_id": serializers.IntegerField(),
            "user_email": serializers.EmailField(),
            "expires_at": serializers.DateTimeField(),
            "invitation_url": serializers.CharField(),
            "email_sent": serializers.BooleanField(),
        })})
    @action(detail=False, methods=['post'], url_path='resend')
    def resend(self, request):
        """Resend an invitation: a new link for the days chosen, and the old one cancelled.
        Whoever may invite (add_user) — the link is a way into the account."""
        from Tracker.services.core.sign_in import create_invitation, invitation_url, is_set_up, link_days
        if not request.user.has_tenant_perm('add_user'):
            return Response({"detail": "Sending invitations needs the permission to add users."},
                            status=status.HTTP_403_FORBIDDEN)

        invitation_id = request.data.get('invitation_id')
        user_id = request.data.get('user_id')

        if not invitation_id and not user_id:
            return Response({"detail": "invitation_id or user_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        # Only this tenant's (get_queryset) — the unscoped lookup let any tenant resend
        # another's and take the link (security hotfix 12/17).
        invitations = self.get_queryset()
        try:
            invitation = (invitations.filter(id=int(invitation_id)).first() if invitation_id
                          else invitations.filter(user_id=int(user_id)).order_by('-sent_at').first())
        except (TypeError, ValueError):
            invitation = None
        if invitation is None:
            return Response({"detail": "Invitation not found"}, status=status.HTTP_404_NOT_FOUND)
        from Tracker.services.core.sign_in import invitation_link_refusal
        refusal = invitation_link_refusal(invitation.user, issuer=request.user, tenant=self.tenant)
        if refusal:
            return Response({"detail": refusal}, status=status.HTTP_403_FORBIDDEN)
        try:
            days = link_days(request.data.get('valid_days'))
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        # Can't resend accepted invitations
        if invitation.accepted_at:
            return Response({"detail": "Cannot resend an accepted invitation"}, status=status.HTTP_400_BAD_REQUEST)

        if is_set_up(invitation.user):
            return Response({"detail": "This account is already set up — create a reset link for it instead.",
                             "code": "already_set_up"}, status=status.HTTP_400_BAD_REQUEST)

        # A new invitation, the old one cancelled (create_invitation does both).
        new_invitation = create_invitation(invitation.user, invited_by=request.user, days=days)

        # Email is a bonus: the link below is the invitation (sign-in never depends on mail).
        email_sent = bool(settings.EMAIL_ENABLED)
        if email_sent:
            try:
                from Tracker.email_notifications import send_invitation_email
                send_invitation_email(new_invitation.id, immediate=False)
            except Exception:  # noqa: BLE001 - the link is returned regardless
                email_sent = False
                logging.getLogger(__name__).warning(
                    "Invitation email dispatch failed for invitation %s; returning link only",
                    new_invitation.id, exc_info=True)

        return Response({"detail": "Invitation resent successfully", "invitation_id": new_invitation.id,
                         "user_email": new_invitation.user.email, "expires_at": new_invitation.expires_at,
                         "invitation_url": invitation_url(new_invitation), "email_sent": email_sent},
                        status=status.HTTP_200_OK)

    def get_client_ip(self, request):
        """Trusted client IP (edge-set header, not spoofable X-Forwarded-For).
        Delegates to the shared resolver — see Tracker/throttling.py."""
        from Tracker.throttling import get_client_ip as _trusted_client_ip
        return _trusted_client_ip(request)


# ===== DOCUMENT VIEWSETS =====

@extend_schema_view(
    # `needs_my_approval` is read straight off query_params in get_queryset
    # rather than through filterset_fields, so drf-spectacular cannot see it and
    # the generated client did not know the param existed. Callers had to cast
    # the mismatch away, which is indistinguishable from the case where a filter
    # is genuinely undeclared and silently dropped. Declaring it keeps the two
    # apart. (Same treatment as inspection_pending on MaterialLots.)
    list=extend_schema(parameters=[
        OpenApiParameter(
            name='needs_my_approval', type=OpenApiTypes.BOOL, required=False,
            description=(
                "'true' narrows to documents with a pending ApprovalRequest on "
                "which the calling user is an eligible approver."
            ),
        ),
    ]),
    create=extend_schema(request={'multipart/form-data': DocumentsSerializer}),
    update=extend_schema(request={'multipart/form-data': DocumentsSerializer}),
    partial_update=extend_schema(request={'multipart/form-data': DocumentsSerializer})
)
class DocumentViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """ViewSet for managing document attachments (universal infrastructure)"""
    queryset = Documents.unscoped.all()
    serializer_class = DocumentsSerializer
    parser_classes = [parsers.MultiPartParser, parsers.FormParser, parsers.JSONParser]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    # Link-aware: filtering by content_type+object_id returns docs attached via
    # the primary GFK OR a secondary DocumentLink. See DocumentFilter.
    filterset_class = DocumentFilter
    search_fields = ["file_name", "uploaded_by__email"]
    ordering_fields = ["upload_date", "version", "file_name"]
    ordering = ["-upload_date"]

    # attach/detach manage DocumentLink rows, not the Document itself, so they
    # gate on the DocumentLink CRUD perms rather than the POST→add_documents
    # default. crud_exempt skips that default so the action perm is the sole gate.
    action_permissions = {
        'attach': ['add_documentlink'],
        'detach': ['delete_documentlink'],
        # Putting an approved document in force, and retiring one, are the document
        # controller's acts — not anyone who can upload (the POST default).
        'release': ['release_documents'],
        'mark_obsolete': ['release_documents'],
        # Putting one back in force after a mistaken obsolete — the same act.
        'reinstate': ['release_documents'],
    }
    crud_exempt_actions = {'attach', 'detach', 'release', 'mark_obsolete', 'reinstate'}

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Documents.objects.none()

        # Layered security filtering:
        # 1. Tenant scoping (from TenantScopedMixin via super())
        # 2. User filtering (export control + classification + ownership)
        queryset = (
            super().get_queryset()
            .select_related("uploaded_by", "content_type")
        )

        # Handle needs_my_approval filter
        needs_my_approval = self.request.query_params.get('needs_my_approval', '').lower() == 'true'
        if needs_my_approval:
            queryset = queryset.filter(id__in=self._needs_my_approval_ids())

        return queryset

    def _needs_my_approval_ids(self):
        """Documents waiting on the caller's approval, by the approvals inbox's own rule
        (pending_approvals_for: own requests, claimed group requests and other stages
        left out). The dashboard count and this list each kept a looser copy, and read
        2 beside a list of 1 (walk 2026-12-02, Z4)."""
        from uuid import UUID
        from Tracker.services.core.approval import pending_approvals_for
        doc_ct = ContentType.objects.get_for_model(Documents)
        # tenant-safe: ApprovalRequest.objects auto-scopes to the request's tenant
        ids = (pending_approvals_for(ApprovalRequest.objects.filter(content_type=doc_ct),
                                     self.request.user, self.tenant)
               .values_list('object_id', flat=True).distinct())
        return [UUID(oid) for oid in ids if oid]

    def perform_create(self, serializer):
        from Tracker.services.export_control import ExportControlService
        ExportControlService.assert_can_classify(
            self.request.user, serializer.validated_data.get('classification'))
        doc = serializer.save(
            uploaded_by=self.request.user
        )  # Note: Embedding is automatically triggered by the post_save signal in signals.py

    def perform_update(self, serializer):
        from rest_framework.exceptions import PermissionDenied
        instance = self.get_object()
        old_file = instance.file
        old_ai_readable = instance.ai_readable
        old_status = instance.status
        new_status = serializer.validated_data.get('status', old_status)

        # Block file changes on approved/released documents
        if instance.status in ('APPROVED', 'RELEASED'):
            if 'file' in serializer.validated_data:
                raise serializers.ValidationError({
                    "file": "Cannot change file on approved/released documents. Create a new revision instead."
                })

        # Enforce approval requirement when transitioning to RELEASED
        if new_status == 'RELEASED' and old_status != 'RELEASED':
            if instance.document_type and instance.document_type.requires_approval:
                # Check if document has an approved ApprovalRequest
                from Tracker.models import ApprovalRequest, Approval_Status_Type
                content_type = ContentType.objects.get_for_model(instance)
                # tenant-safe: instance is tenant-scoped (from get_object); RLS enforced on viewset
                has_approval = ApprovalRequest.objects.filter(
                    content_type=content_type,
                    object_id=str(instance.id),
                    status=Approval_Status_Type.APPROVED
                ).exists()

                if not has_approval:
                    raise serializers.ValidationError({
                        "status": f"Cannot release document of type '{instance.document_type.name}' without approval. "
                                  "Submit for approval first using the submit-for-approval endpoint."
                    })

        # Choosing the level at upload is anyone's; changing it afterwards is classify_documents.
        new_classification = serializer.validated_data.get('classification', instance.classification)
        if new_classification != instance.classification:
            if not self.request.user.has_tenant_perm('classify_documents'):
                raise PermissionDenied("Changing a document's classification needs the classify documents permission.")
            from Tracker.services.export_control import ExportControlService
            ExportControlService.assert_can_classify(self.request.user, new_classification)

        doc = serializer.save()

        # Handle AI readability changes
        if doc.archived:
            # Archived documents should not be AI readable
            if doc.ai_readable:
                doc.ai_readable = False
                doc.save(update_fields=["ai_readable"])
                # Clean up existing chunks
                doc.chunks.all().delete()
        elif doc.ai_readable and not old_ai_readable:
            # User wants to make it AI readable
            # Note: Embedding is automatically triggered by the post_save signal in signals.py
            pass
        elif not doc.ai_readable and old_ai_readable:
            # User wants to make it NOT AI readable - clean up chunks
            doc.chunks.all().delete()
        elif doc.ai_readable and 'file' in serializer.validated_data and old_file != doc.file:
            # File changed and user wants it to remain AI readable - re-embed
            doc.chunks.all().delete()  # Clean up old chunks
            # Note: Re-embedding is automatically triggered by the post_save signal in signals.py

    def perform_destroy(self, instance):
        from Tracker.services.core.documents import discard_document
        discard_document(instance)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()

        # Use model method for access logging
        instance.log_access(request.user, request)

        return Response(self.get_serializer(instance).data)

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        """Download the actual file"""
        document = self.get_object()

        # Log access as download (not just view)
        document.log_access(request.user, request, action_type='download')

        if not document.file:
            return Response({"detail": "No file attached"}, status=status.HTTP_404_NOT_FOUND)

        try:
            response = FileResponse(
                document.file.open('rb'),
                as_attachment=True,
                filename=document.file_name or os.path.basename(document.file.name)
            )
            return response
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Error serving file: {e}")
            return Response(
                {"detail": "Error serving file"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    # No body. Without request=None the inferred schema is Documents, which the
    # generated client then requires and rejects the call against.
    #
    # The response is an ApprovalRequest, not a Document. Undeclared it inferred
    # Documents, so the client rejected the *response* after the server had
    # already created the approval request -- the submit succeeded and the UI
    # reported failure, inviting a retry that creates a second request.
    @extend_schema(
        request=None,
        responses={201: ApprovalRequestSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='submit-for-approval')
    def submit_for_approval(self, request, pk=None):
        """Submit document for approval workflow"""
        document = self.get_object()

        try:
            approval_request = document.submit_for_approval(request.user)
            from Tracker.serializers.core import ApprovalRequestSerializer
            return Response(
                ApprovalRequestSerializer(approval_request, context={'request': request}).data,
                status=status.HTTP_201_CREATED
            )
        except ValueError as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to submit for approval: {e}")
            return Response(
                {"detail": "Failed to submit for approval"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    def _resolve_link_target(self, request):
        """Resolve (content_type, object_id) from the request body to a live,
        tenant-scoped target instance. Returns (target, error_response)."""
        content_type_id = request.data.get('content_type')
        object_id = request.data.get('object_id')
        if not content_type_id or not object_id:
            return None, Response(
                {"detail": "Both 'content_type' (id) and 'object_id' are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            ct = ContentType.objects.get_for_id(content_type_id)
        except ContentType.DoesNotExist:
            return None, Response(
                {"detail": "Unknown content_type."}, status=status.HTTP_400_BAD_REQUEST,
            )
        model = ct.model_class()
        if model is None:
            return None, Response(
                {"detail": "content_type resolves to no model."}, status=status.HTTP_400_BAD_REQUEST,
            )
        # The same rule as a document's own record: in the tenant, and viewable.
        from Tracker.services.core.documents import link_target_refusal
        why = link_target_refusal(request.user, ct, object_id)
        if why:
            return None, Response({"detail": why}, status=status.HTTP_400_BAD_REQUEST)
        # tenant-safe: `.objects` auto-scopes (checked just above).
        return model.objects.filter(pk=object_id).first(), None

    def _links_payload(self, document):
        """Lightweight representation of a document's live secondary links.

        attach/detach return THIS rather than the full DocumentsSerializer: the
        full serializer builds the `file` absolute URL (slow, and raises under
        DEBUG=False when the request host isn't in ALLOWED_HOSTS), and the
        frontend ignores the body anyway — it invalidates and refetches the
        document via GET. Mirrors DocumentsSerializer.get_links.
        """
        return {"links": [
            {
                "id": link.id,
                "content_type": link.content_type_id,
                "model": link.content_type.model if link.content_type else None,
                "object_id": link.object_id,
                "target_str": str(link.content_object) if link.content_object else None,
            }
            for link in document.links.filter(archived=False).select_related("content_type")
        ]}

    @extend_schema(
        request=inline_serializer(name="DocumentLinkTargetRequest", fields={
            "content_type": serializers.IntegerField(),
            "object_id": serializers.CharField(),
        }),
        responses=inline_serializer(name="DocumentLinksResponse", fields={
            "links": serializers.ListField(child=serializers.DictField()),
        }),
    )
    @action(detail=True, methods=['post'])
    def attach(self, request, pk=None):
        """Attach this document to an additional target (secondary association).

        Body: {content_type: <id>, object_id: <pk>}. Idempotent; revives a
        previously detached link. Never affects the primary GFK owner.
        Returns the document's current `links`.
        """
        document = self.get_object()
        target, error = self._resolve_link_target(request)
        if error is not None:
            return error
        from Tracker.services.core.documents import attach_document_to
        attach_document_to(document, target)
        return Response(self._links_payload(document))

    @extend_schema(
        request=inline_serializer(name="DocumentLinkDetachRequest", fields={
            "content_type": serializers.IntegerField(),
            "object_id": serializers.CharField(),
        }),
        responses=inline_serializer(name="DocumentLinksDetachResponse", fields={
            "links": serializers.ListField(child=serializers.DictField()),
        }),
    )
    @action(detail=True, methods=['post'])
    def detach(self, request, pk=None):
        """Remove a secondary association from this document.

        Body: {content_type: <id>, object_id: <pk>}. Soft-deletes the link;
        no-op if none exists. Never affects the primary GFK owner.
        Returns the document's current `links`.
        """
        document = self.get_object()
        target, error = self._resolve_link_target(request)
        if error is not None:
            return error
        from Tracker.services.core.documents import detach_document_from
        detach_document_from(document, target)
        return Response(self._links_payload(document))

    # Undeclared, the body fell back to DocumentsRequest — the whole document,
    # requiring file + file_name and with no `change_justification` field at
    # all. So the generated client rejected the real payload outright (revise
    # was dead through the UI), and had it not, zod would have stripped the
    # justification, which this action requires and which is the compliance
    # record for why the revision exists.
    @extend_schema(
        request=inline_serializer(
            name='DocumentReviseRequest',
            fields={
                'change_justification': serializers.CharField(
                    help_text='Why this revision exists. Required.'),
                'file': serializers.FileField(
                    required=False,
                    help_text='New file for the revision. Omit to keep the current one.'),
                'file_name': serializers.CharField(required=False),
            },
        ),
        responses={200: DocumentsSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'])
    def revise(self, request, pk=None):
        """Create a new revision of this document.

        Requires:
        - file: The new file for the revision (optional - can keep same file)
        - change_justification: Reason for the revision (required)

        The new version will:
        - Increment the version number
        - Link to the previous version
        - Reset status to DRAFT
        - Preserve document_type, classification, and linked object
        """
        document = self.get_object()

        # Validate change justification is provided
        change_justification = request.data.get('change_justification', '').strip()
        if not change_justification:
            return Response(
                {"detail": "change_justification is required when creating a revision"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Check document is current version
        if not document.is_current_version:
            return Response(
                {"detail": "Can only create revisions from the current version"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # A revision would strand the pending approval on the version it replaces.
        if document.status == 'UNDER_REVIEW':
            return Response(
                {"detail": "This document is awaiting approval. Withdraw the request, or wait "
                           "for it to be decided, before revising it."},
                status=status.HTTP_400_BAD_REQUEST
            )

        new_file = request.FILES.get('file')
        if new_file:
            try:
                DocumentsSerializer().validate_file(new_file)
            except serializers.ValidationError as e:
                return Response({"file": e.detail}, status=status.HTTP_400_BAD_REQUEST)

        try:
            # Build field updates for new version
            field_updates = {
                'change_justification': change_justification,
                'status': 'DRAFT',
                'approved_by': None,
                'approved_at': None,
                'uploaded_by': request.user,
            }

            # Handle new file if provided
            if new_file:
                field_updates['file'] = new_file
                field_updates['file_name'] = request.data.get('file_name', new_file.name)
                # Auto-detect if image
                field_updates['is_image'] = new_file.content_type.startswith('image/')

            # Create new version using model method
            new_version = document.create_new_version(**field_updates)

            serializer = self.get_serializer(new_version, context={'request': request})
            return Response(serializer.data, status=status.HTTP_201_CREATED)

        except ValueError as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to create revision: {e}")
            return Response(
                {"detail": "Failed to create revision"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    # Undeclared, spectacular assumed the detail serializer — a single object —
    # while this returns `many=True`. The generated client then rejected every
    # response with "expected object, received array", so the version-history
    # panel never had data. pagination_class=None because the action returns a
    # bare list, not a paginated envelope.
    @extend_schema(responses=DocumentsSerializer(many=True))
    @action(detail=True, methods=['get'], url_path='version-history',
            pagination_class=None)
    def version_history(self, request, pk=None):
        """Get the full version history for this document"""
        document = self.get_object()
        versions = document.get_version_history()
        serializer = self.get_serializer(versions, many=True, context={'request': request})
        return Response(serializer.data)

    @extend_schema(
        request=inline_serializer(
            name='DocumentReleaseRequest',
            fields={'effective_date': serializers.DateField(required=False)},
        ),
        responses={200: DocumentsSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'])
    def release(self, request, pk=None):
        """
        Release an approved document.

        Sets status to RELEASED and calculates compliance dates (effective_date,
        review_date, retention_until) based on document_type settings.

        Optional body:
        - effective_date: Override the effective date (ISO format, defaults to today)
        """
        document = self.get_object()

        effective_date = None
        if 'effective_date' in request.data:
            from datetime import datetime
            try:
                effective_date = datetime.strptime(request.data['effective_date'], '%Y-%m-%d').date()
            except ValueError:
                return Response(
                    {"detail": "effective_date must be in YYYY-MM-DD format"},
                    status=status.HTTP_400_BAD_REQUEST
                )

        try:
            document.release(request.user, effective_date)
            return Response(
                self.get_serializer(document, context={'request': request}).data,
                status=status.HTTP_200_OK
            )
        except ValueError as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )

    @extend_schema(
        request=None,
        responses={200: DocumentsSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='mark-obsolete')
    def mark_obsolete(self, request, pk=None):
        """
        Mark a released/approved document as obsolete.

        Sets status to OBSOLETE and records the obsolete_date.
        """
        document = self.get_object()

        try:
            document.mark_obsolete(request.user)
            return Response(
                self.get_serializer(document, context={'request': request}).data,
                status=status.HTTP_200_OK
            )
        except ValueError as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )

    @extend_schema(
        request=inline_serializer('ReinstateDocumentInput', fields={'reason': serializers.CharField()}),
        responses={200: DocumentsSerializer, 400: OpenApiTypes.OBJECT},
        description="Put a document made obsolete by mistake back in force, with a reason — "
                    "only if no later revision replaced it.",
    )
    @action(detail=True, methods=['post'], url_path='reinstate')
    def reinstate(self, request, pk=None):
        from Tracker.services.core.documents import reinstate_document
        try:
            document = reinstate_document(self.get_object(), request.user, request.data.get('reason', ''))
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(document, context={'request': request}).data)

    @extend_schema(responses=DocumentsSerializer(many=True))
    @action(detail=False, methods=['get'], url_path='due-for-review')
    def due_for_review(self, request):
        """
        Get documents that are due for periodic review.

        Returns documents where review_date <= today.
        """
        queryset = self.get_queryset().filter(
            review_date__lte=tenant_today(self.tenant),
            status='RELEASED'
        ).order_by('review_date')

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True, context={'request': request})
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True, context={'request': request})
        return Response(serializer.data)

    @extend_schema(
        responses=inline_serializer(
            name="DocumentStatsResponse",
            fields={
                "total": serializers.IntegerField(),
                "pending_approval": serializers.IntegerField(),
                "needs_my_approval": serializers.IntegerField(),
                "my_uploads": serializers.IntegerField(),
                "recent_count": serializers.IntegerField(),
                "due_for_review": serializers.IntegerField(),
                "released": serializers.IntegerField(),
                "obsolete": serializers.IntegerField(),
                "by_classification": serializers.DictField(child=serializers.IntegerField()),
                "by_status": serializers.DictField(child=serializers.IntegerField()),
            },
        ),
    )
    @action(detail=False, methods=['get'])
    def stats(self, request):
        """Get document statistics for dashboard"""
        user = request.user
        queryset = self.get_queryset()

        # Get pending approval count for documents
        doc_ct = ContentType.objects.get_for_model(Documents)
        # tenant-safe: viewset runs inside tenant-scoped request context with RLS enforced
        pending_approval_ids = ApprovalRequest.objects.filter(
            content_type=doc_ct,
            status='PENDING'
        ).values_list('object_id', flat=True)

        # The same rule as the list's needs_my_approval filter, so the count and the list
        # it links to agree.
        needs_my_uuid_ids = self._needs_my_approval_ids()

        # Convert string object_ids to UUIDs for proper comparison
        from uuid import UUID
        pending_uuid_ids = [UUID(oid) for oid in pending_approval_ids if oid]

        # DMS Compliance: Count documents due for review
        today = tenant_today(self.tenant)
        due_for_review_count = queryset.filter(
            review_date__lte=today,
            status='RELEASED'
        ).count()

        stats = {
            'total': queryset.count(),
            'pending_approval': queryset.filter(id__in=pending_uuid_ids).count(),
            'needs_my_approval': queryset.filter(id__in=needs_my_uuid_ids).count(),
            'my_uploads': queryset.filter(uploaded_by=user).count(),
            'by_classification': {},
            'by_status': {},
            'recent_count': queryset.filter(
                # A DateField: the plant's day, not the server's (batch 61).
                upload_date__gte=tenant_today(self.tenant) - timezone.timedelta(days=30)
            ).count(),
            # DMS Compliance stats
            'due_for_review': due_for_review_count,
            'released': queryset.filter(status='RELEASED').count(),
            'obsolete': queryset.filter(status='OBSOLETE').count(),
        }

        # Count by classification
        for doc in queryset.values('classification').annotate(count=models.Count('id')):
            if doc['classification']:
                stats['by_classification'][doc['classification'].lower()] = doc['count']

        # Count by status
        for doc in queryset.values('status').annotate(count=models.Count('id')):
            if doc['status']:
                stats['by_status'][doc['status'].lower()] = doc['count']

        return Response(stats)

    @extend_schema(responses=DocumentsSerializer(many=True))
    @action(detail=False, methods=['get'], url_path='my-uploads', permission_classes=[IsAuthenticated, TenantAccessPermission])
    def my_uploads(self, request):
        """Get documents uploaded by the current user"""
        queryset = self.get_queryset().filter(uploaded_by=request.user)
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(responses=DocumentsSerializer(many=True))
    @action(detail=False, methods=['get'], url_path='recent')
    def recent(self, request):
        """Get recently updated documents (paginated; defaults to 10 per page)."""
        queryset = self.get_queryset().order_by('-updated_at')
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)


# ===== DOCUMENT TYPE VIEWSET =====

class DocumentTypeViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """ViewSet for managing document types"""
    queryset = DocumentType.unscoped.all()
    serializer_class = DocumentTypeSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['requires_approval']
    search_fields = ['name', 'code', 'description']
    ordering_fields = ['name', 'code', 'created_at']
    ordering = ['name']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return DocumentType.objects.none()
        return super().get_queryset().filter(archived=False)


# ===== CONTENT TYPE & AUDIT LOG VIEWSETS =====

class ContentTypeViewSet(ReadOnlyModelViewSet):
    queryset = ContentType.objects.all()
    serializer_class = ContentTypeSerializer
    pagination_class = None  # Content types are a small fixed set, no need to paginate

    # Content types are framework metadata (model name → numeric id),
    # not tenant data — the ids already appear in every GFK field of
    # every API response. The default permission stack's
    # TenantModelPermissions would demand `view_contenttype`, which
    # only admin groups carry; that silently broke the frontend's
    # content-type mapping (and with it the approval signature panels)
    # for every non-admin user. Authenticated + tenant access is the
    # right gate.
    permission_classes = [IsAuthenticated, TenantAccessPermission]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return ContentType.objects.none()

        return ContentType.objects.all()


class LogEntryViewSet(viewsets.ReadOnlyModelViewSet):
    # The content type is read per row (its model name and label): joined, not fetched.
    queryset = LogEntry.objects.select_related('content_type')
    serializer_class = AuditLogSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ["actor", "content_type", "object_pk", "action"]
    search_fields = ["object_repr", "changes"]
    ordering_fields = ["timestamp"]
    ordering = ["-timestamp"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return LogEntry.objects.none()

        # LogEntry has no tenant column (and no SecureManager): scoped by the tenant
        # stamped on each entry when written (audit_visibility.tenant_entries_q — the
        # record's tenant, not the actor's home one). Entries with no actor stay out of
        # the browse list below unless the record is one the reader can open.
        # A content type is a number; anything else is a 400, not a 500 from the query.
        raw_ct = self.request.query_params.get('content_type')
        from Tracker.utils.ids import whole_number
        if raw_ct not in (None, '') and whole_number(raw_ct) is None:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'content_type': 'A content type id is a whole number.'})

        if self.request.user.is_superuser:
            return self.queryset

        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return LogEntry.objects.none()

        from Tracker.services.core.audit_visibility import tenant_entries_q
        qs = self.queryset.filter(tenant_entries_q(tenant)).exclude(
            actor__isnull=True, additional_data__tenant_id__isnull=True)
        if self.action == 'list':
            # One record's history includes the changes nobody made in a request — a
            # Celery task, a beat job, an import, a command (actor None). Hidden by the
            # actor scope above, a received and held lot read "No recorded changes"
            # while its trail held four entries (walk 2026-12-02). Safe on ONE record
            # the reader can open: that check is what proves the record is this tenant's.
            # The browse list keeps the actor scope (nothing on an actor-less entry says
            # whose it is without joining every audited table).
            from django.db.models import Q
            from Tracker.services.core.audit_visibility import system_entries_visible
            params = self.request.query_params
            ct_id, object_pk = params.get('content_type'), params.get('object_pk')
            if ct_id and object_pk and system_entries_visible(ct_id, object_pk, self.request.user):
                qs = self.queryset.filter(tenant_entries_q(tenant) | Q(actor__isnull=True),
                                          content_type_id=ct_id, object_pk=object_pk)
            # Row visibility follows the record: an entry about something the reader
            # can't open is not theirs to read (services/core/audit_visibility.py).
            from Tracker.services.core.audit_visibility import visible_entries
            qs = visible_entries(qs, self.request.user,
                                 content_type_id=self.request.query_params.get('content_type'))
        return qs

    def list(self, request, *args, **kwargs):
        # One record's history (content_type + object_pk — the History card, a detail
        # page's audit trail) needs only view_logentry. Browsing changes across records
        # is the audit trail itself, and needs view_auditlog.
        from rest_framework.exceptions import PermissionDenied
        from Tracker.services.core.audit_visibility import can_browse
        params = request.query_params
        one_record = bool(params.get('content_type') and params.get('object_pk'))
        if not one_record and not can_browse(request.user):
            raise PermissionDenied(
                "Browsing the audit trail needs the audit-log permission. The history of "
                "a record you can open is on that record.")
        return super().list(request, *args, **kwargs)

    def get_object(self):
        from django.http import Http404
        from Tracker.services.core.audit_visibility import visible_entries
        obj = super().get_object()
        if not visible_entries(LogEntry.objects.filter(pk=obj.pk), self.request.user,
                               content_type_id=obj.content_type_id).exists():
            raise Http404
        return obj

    @extend_schema(
        responses={(200, 'text/csv'): OpenApiTypes.BINARY,
                   (200, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'): OpenApiTypes.BINARY},
        description="Export the audit-log entries matching the current filters and search, "
                    "as CSV or Excel. Needs export_auditlog; refused past the export row limit. "
                    "Each export is itself recorded as an access.",
    )
    @action(detail=False, methods=['get'], url_path=r'export/(?P<export_format>csv|xlsx)')
    def export_data(self, request, export_format: str):
        """Export the filtered audit trail (user decision 2026-10-28). Gated on
        export_auditlog — defined and granted, and until now checked nowhere."""
        import io
        import pandas as pd
        from django.http import HttpResponse
        from rest_framework.exceptions import PermissionDenied, ValidationError
        from Tracker.services.core.access_log import record_access
        from Tracker.services.core.audit_visibility import can_browse, visible_entries
        from Tracker.services.spreadsheet_safety import csv_safe
        from Tracker.throttling import get_client_ip
        from Tracker.viewsets.mixins.data_export import MAX_EXPORT_ROWS

        user = request.user
        if not (user.is_superuser or user.has_tenant_perm('export_auditlog')) or not can_browse(user):
            raise PermissionDenied("Exporting the audit log needs the export audit log permission.")
        # The list's own scoping and row visibility, then its filters, search and order.
        qs = self.get_queryset()
        if not user.is_superuser:
            qs = visible_entries(qs, user, content_type_id=request.query_params.get('content_type'))
        qs = self.filter_queryset(qs).select_related('actor', 'content_type')
        row_count = qs.count()
        if row_count > MAX_EXPORT_ROWS:
            raise ValidationError({'detail': (
                f"{row_count:,} rows is more than one export returns ({MAX_EXPORT_ROWS:,}). "
                "Filter the list first, then export.")})

        actions = dict(LogEntry.Action.choices)
        df = pd.DataFrame([{
            'Timestamp': e.timestamp.isoformat(),
            'User': (e.actor.display_name if e.actor else 'System'),
            'Action': actions.get(e.action, e.action),
            'Record type': e.content_type.name if e.content_type else '',
            'Record': e.object_repr,
            'Record id': e.object_pk,
            'Changes': e.changes if isinstance(e.changes, str) else str(e.changes or ''),
            'IP address': e.remote_addr or '',
        } for e in qs], columns=['Timestamp', 'User', 'Action', 'Record type', 'Record',
                                 'Record id', 'Changes', 'IP address'])
        from Tracker.services.core.clock import tenant_today
        filename = f"audit-log-{tenant_today(getattr(request, 'tenant', None)).isoformat()}.{export_format}"
        if export_format == 'csv':
            content = df.map(csv_safe).to_csv(index=False).encode('utf-8-sig')
            content_type = 'text/csv'
        else:
            from Tracker.services.spreadsheet_safety import xlsx_bytes
            content = xlsx_bytes(df, 'Audit log')
            content_type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        response = HttpResponse(content, content_type=content_type)
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        record_access(
            obj=LogEntry, user=user, action_type='bulk_export',
            object_repr=f'Export {export_format}: Audit log ({row_count} rows)',
            remote_addr=get_client_ip(request),
            payload={'model': 'LogEntry', 'export_format': export_format, 'row_count': row_count,
                     'filename': filename, 'filters': dict(request.query_params.lists())},
        )
        return response


class RecordEditViewSet(viewsets.ReadOnlyModelViewSet):
    """Correction reasons on one record: each field someone corrected, old -> new, and
    why. Read like the record's audit history — `view_recordedit` plus being able to
    open the record (services/core/audit_visibility.can_open_record). There is no
    cross-record listing; that is the audit trail's job."""
    serializer_class = RecordEditSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['content_type', 'object_id']
    pagination_class = None

    def get_queryset(self):
        from Tracker.models import RecordEdit
        if getattr(self, 'swagger_fake_view', False):
            return RecordEdit.unscoped.none()
        return RecordEdit.objects.select_related('edited_by').order_by('-edited_at')

    @extend_schema(parameters=[
        OpenApiParameter('content_type', int, required=True),
        OpenApiParameter('object_id', str, required=True),
    ])
    def list(self, request, *args, **kwargs):
        from rest_framework.exceptions import ValidationError, PermissionDenied
        from Tracker.services.core.audit_visibility import can_open_record
        ct, oid = request.query_params.get('content_type'), request.query_params.get('object_id')
        if not (ct and oid):
            raise ValidationError("Corrections are read per record: pass content_type and object_id.")
        # A content type is its id; a name (`parts`) reached the lookup and 500ed.
        from Tracker.utils.ids import whole_number
        if whole_number(ct) is None:
            raise ValidationError({"content_type": "A content type id (a number)."})
        try:
            import uuid
            uuid.UUID(str(oid))
        except ValueError:
            raise ValidationError({"object_id": "A record id (a UUID)."})
        if not can_open_record(ct, oid, request.user):
            raise PermissionDenied("You can't open this record, so its corrections aren't yours to read.")
        return super().list(request, *args, **kwargs)

    def get_object(self):
        from django.http import Http404
        from Tracker.services.core.audit_visibility import can_open_record
        obj = super().get_object()
        if not can_open_record(obj.content_type_id, obj.object_id, self.request.user):
            raise Http404
        return obj


# ===== APPROVAL WORKFLOW VIEWSETS =====

@extend_schema_view(
    list=extend_schema(
        description="List approval templates with filtering and search",
        parameters=[
            OpenApiParameter(name='active', description='Filter by active status', required=False, type=bool),
        ]
    ),
    create=extend_schema(description="Create a new approval template"),
    retrieve=extend_schema(description="Retrieve a specific approval template"),
    update=extend_schema(description="Update an approval template"),
    partial_update=extend_schema(description="Partially update an approval template"),
    destroy=extend_schema(description="Soft delete an approval template")
)
class ApprovalTemplateViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing approval templates.

    Approval templates define the rules and default settings for approval workflows,
    including approver assignments, sequence types, delegation policies, and SLA settings.
    """
    queryset = ApprovalTemplate.unscoped.all()
    serializer_class = ApprovalTemplateSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['approval_type', 'approval_flow_type', 'delegation_policy', 'approval_sequence']
    search_fields = ['template_name', 'approval_type']
    ordering_fields = ['template_name', 'created_at', 'updated_at']
    ordering = ['template_name']
    # No deactivate / activate (user decision 2026-10-29): lookups never honoured a
    # deactivated template, so the switch promised a control that did nothing. A
    # template changes by editing it (a new version) or is archived.

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return ApprovalTemplate.objects.none()
        return super().get_queryset().select_related().prefetch_related('default_approvers', 'default_groups')

    @extend_schema(
        description=(
            "Create a new revision of an ApprovalTemplate. "
            "Returns the new version with incremented version number. "
            "M2M default_approvers and default_groups are copied to the new version."
        ),
        request={
            "application/json": {
                "type": "object",
                "required": ["change_description"],
                "properties": {
                    "change_description": {
                        "type": "string",
                        "description": "Human narrative of what changed and why (ISO 9001 4.4)."
                    },
                },
            }
        },
        responses={201: ApprovalTemplateSerializer},
    )
    @action(detail=True, methods=['post'], url_path='revisions')
    def create_revision(self, request, pk=None):
        """Create a new version of this approval template.

        PATCH routes content edits through create_new_version via the
        serializer's update() method. This endpoint is the explicit
        "create a new revision" path when callers want full control.
        Returns 201 with the new version.
        """
        from Tracker.services.core.approval_template import (
            create_new_approval_template_version,
        )

        template = self.get_object()
        change_description = request.data.get('change_description', '')

        try:
            new_version = create_new_approval_template_version(
                template,
                user=request.user,
                change_description=change_description,
            )
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            ApprovalTemplateSerializer(new_version, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema_view(
    list=extend_schema(
        description="List approval requests with filtering and search",
        parameters=[
            OpenApiParameter(name='requested_by', description='Filter by requester user ID', required=False, type=int),
            OpenApiParameter(name='overdue', description='Show only overdue approvals', required=False, type=bool),
        ]
    ),
    create=extend_schema(description="Create a new approval request"),
    retrieve=extend_schema(description="Retrieve a specific approval request"),
    update=extend_schema(description="Update an approval request"),
    partial_update=extend_schema(description="Partially update an approval request"),
    destroy=extend_schema(description="Cancel an approval request")
)
class ApprovalRequestViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing approval requests.

    Approval requests track the approval workflow for specific content objects,
    managing approver assignments, responses, status tracking, and escalations.
    """
    queryset = ApprovalRequest.unscoped.all()
    serializer_class = ApprovalRequestSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['status', 'approval_type', 'requested_by', 'content_type', 'object_id']
    search_fields = ['approval_number', 'reason', 'notes']
    ordering_fields = ['requested_at', 'completed_at', 'due_date', 'approval_number']
    ordering = ['-requested_at']
    pagination_class = LimitOffsetPagination
    action_permissions = {
        'submit_response': ['respond_to_approval'],
        'claim': ['respond_to_approval'],
        'withdraw_response': ['respond_to_approval'],
        # The requester's own act on their own request — the service checks it is
        # theirs; anyone who can see it may be the one who asked.
        'withdraw': ['view_approvalrequest'],
    }
    # Responding to (or claiming) an approval is not creating an
    # ApprovalRequest, so the POST→add_approvalrequest CRUD gate must not
    # apply here — an eligible approver legitimately lacks
    # `add_approvalrequest`. `respond_to_approval` (above) + the
    # per-instance group-eligibility check inside the service are the
    # real gates.
    crud_exempt_actions = {'submit_response', 'claim', 'withdraw_response', 'withdraw'}

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return ApprovalRequest.objects.none()

        # Apply tenant scoping first, then user-level filtering
        queryset = super().get_queryset()
        queryset = queryset.select_related(
            'requested_by', 'content_type'
        ).prefetch_related(
            'responses', 'responses__approver',
            'approver_assignments', 'approver_assignments__user', 'approver_assignments__assigned_by',
            'group_assignments', 'group_assignments__group'
        )

        # Filter for overdue approvals if requested
        overdue = self.request.query_params.get('overdue', '').lower() == 'true'
        if overdue:
            queryset = [req for req in queryset if req.is_overdue()]
            # Convert back to queryset
            ids = [req.id for req in queryset]
            queryset = ApprovalRequest.objects.filter(id__in=ids)

        return queryset

    def perform_create(self, serializer):
        """Auto-generate approval number and set requested_by. A new request is
        always PENDING — its outcome comes only from approvers' responses."""
        from Tracker.models import Approval_Status_Type
        tenant = self.tenant
        serializer.save(
            tenant=tenant,
            requested_by=self.request.user,
            status=Approval_Status_Type.PENDING,
            approval_number=ApprovalRequest.generate_approval_number(tenant=tenant)
        )

    def update(self, request, *args, **kwargs):
        # PATCH comes through here too. A request's status, subject and requester
        # were all writable, so any staff role could mark a pending approval
        # APPROVED with no signature. It changes only through submit-response,
        # claim, and cancel (DELETE).
        return Response(
            {"detail": "Approval requests can't be edited — they change only when approvers "
                       "respond, claim, or the request is cancelled."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def destroy(self, request, *args, **kwargs):
        """Cancel the approval instead of hard deleting — only while it is pending."""
        from Tracker.services.core.approval import cancel_approval_request
        try:
            cancel_approval_request(self.get_object())
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(status=status.HTTP_204_NO_CONTENT)

    # Returns a list of users, not the ApprovalRequest the undeclared
    # fallback assumed — the client rejected every response with
    # "expected object, received array". pagination_class=None because it
    # returns a bare list.
    @extend_schema(responses=UserSelectSerializer(many=True))
    @action(detail=True, methods=['get'], url_path='pending-approvers',
            pagination_class=None)
    def pending_approvers(self, request, pk=None):
        """Get list of pending approvers for this request"""
        approval = self.get_object()
        pending = approval.get_pending_approvers()
        from Tracker.serializers import UserSelectSerializer
        return Response(UserSelectSerializer(pending, many=True).data)

    @extend_schema(
        request=inline_serializer('WithdrawApprovalInput', fields={'reason': serializers.CharField()}),
        responses={200: ApprovalResponseSerializer},
        description="Withdraw your own response while the request is still open, with a "
                    "reason. You're waited on again and may respond anew; the withdrawn "
                    "answer stays on record.")
    @action(detail=True, methods=['post'], url_path='withdraw-response')
    def withdraw_response(self, request, pk=None):
        from Tracker.services.core.approval import withdraw_response
        approval = self.get_object()
        mine = approval.responses.filter(approver=request.user).first()
        if mine is None:
            return Response({'detail': "You haven't responded to this request."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            mine = withdraw_response(mine, request.user, request.data.get('reason', ''))
        except DjangoPermissionDenied as e:
            return Response({'detail': str(e)}, status=status.HTTP_403_FORBIDDEN)
        except DjangoValidationError as e:
            return Response({'detail': '; '.join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ApprovalResponseSerializer(mine).data)

    @extend_schema(
        request=inline_serializer('WithdrawRequestInput', fields={'reason': serializers.CharField()}),
        responses={200: ApprovalRequestSerializer},
        description="The requester withdraws a request still waiting on its approvers, "
                    "with a reason — to change what was submitted and submit again. A "
                    "document under review goes back to draft.")
    @action(detail=True, methods=['post'], url_path='withdraw')
    def withdraw(self, request, pk=None):
        from Tracker.services.core.approval import withdraw_approval_request
        try:
            approval = withdraw_approval_request(self.get_object(), request.user,
                                                 request.data.get('reason', ''))
        except DjangoPermissionDenied as e:
            return Response({'detail': str(e)}, status=status.HTTP_403_FORBIDDEN)
        except DjangoValidationError as e:
            return Response({'detail': '; '.join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ApprovalRequestSerializer(approval, context={'request': request}).data)

    @extend_schema(
        description="Submit an approval response (approve/reject/delegate) with optional signature + password identity verification.",
        request=inline_serializer(
            name='ApprovalResponseSubmitRequest',
            fields={
                'decision': serializers.ChoiceField(choices=['APPROVED', 'REJECTED', 'DELEGATED']),
                'comments': serializers.CharField(required=False, allow_blank=True),
                'signature_data': serializers.CharField(
                    required=False, allow_blank=True,
                    help_text='Base64 PNG of the drawn signature.',
                ),
                'signature_meaning': serializers.CharField(required=False, allow_blank=True),
                'password': serializers.CharField(
                    required=False, allow_blank=True,
                    help_text='Re-entered account password for identity verification.',
                ),
                'delegate_to': serializers.IntegerField(required=False, allow_null=True),
            },
        ),
        responses={200: ApprovalResponseSerializer},
    )
    @action(detail=True, methods=['post'], url_path='submit-response')
    def submit_response(self, request, pk=None):
        """Submit an approval response (approve/reject/delegate).

        The explicit `@extend_schema(request=...)` matters: without it,
        spectacular defaults the request body to the viewset's
        ApprovalRequestRequest serializer, whose required fields the
        real payload doesn't carry — the generated frontend client then
        rejects every legitimate submit with a request-validation error
        before it leaves the browser.
        """
        # `respond_to_approval` enforced declaratively via action_permissions.
        # Per-instance assignment check (can_approve) remains inline — it's
        # template-binding logic that depends on the specific approval row.
        approval = self.get_object()

        # Check if user is an approver here at all. Whether it's their turn (a
        # sequential request's stage) is the service's to say, with who it's waiting
        # on — can_approve answers both at once and turned "not yet" into a 403.
        if not approval.is_eligible_somewhere(request.user):
            return Response(
                {'detail': 'You are not assigned as an approver for this request'},
                status=status.HTTP_403_FORBIDDEN
            )

        # Validate required fields
        decision = request.data.get('decision')
        if not decision:
            return Response(
                {'detail': 'Decision is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        # A decision an approver can give: a raw WITHDRAWN (that's withdraw_response) or a
        # junk value reached the service, and recomputing then approved the request
        # (change-control hunt round 3).
        from Tracker.models import ApprovalDecision
        if decision not in (ApprovalDecision.APPROVED, ApprovalDecision.REJECTED,
                            ApprovalDecision.DELEGATED):
            return Response(
                {'detail': 'Decision must be Approved, Rejected or Delegated.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            from Tracker.services.core.approval import submit_approval_response
            from Tracker.throttling import get_client_ip
            response = submit_approval_response(
                approval_request=approval,
                approver=request.user,
                decision=decision,
                comments=request.data.get('comments'),
                signature_data=request.data.get('signature_data'),
                signature_meaning=request.data.get('signature_meaning'),
                password=request.data.get('password'),
                ip_address=get_client_ip(request),
                require_signature=True,
                # A delegation names who takes it (A5): it was dropped here.
                delegate_to=request.data.get('delegate_to'),
            )

            return Response(ApprovalResponseSerializer(response).data)

        except Exception as e:
            # str() of a Django ValidationError is its list repr — "['Self-approval…']".
            return Response(
                {'detail': '; '.join(e.messages) if getattr(e, 'messages', None) else str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )

    @extend_schema(
        description="Get all approval requests pending for current user",
        responses={200: ApprovalRequestSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='my-pending', permission_classes=[IsAuthenticated, TenantAccessPermission])
    def my_pending(self, request):
        """Get all approval requests pending for current user"""
        # One definition of "waiting on me" — the "Needs you" list reads the same one.
        from Tracker.services.core.approval import pending_approvals_for
        pending_approvals = pending_approvals_for(self.get_queryset(), request.user,
                                                  getattr(request, 'tenant', None))

        page = self.paginate_queryset(pending_approvals)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(pending_approvals, many=True)
        return Response(serializer.data)

    @extend_schema(
        description=(
            "Approvals the current user can claim: pending, routed to one of "
            "their groups, and not yet claimed or individually assigned."
        ),
        responses={200: ApprovalRequestSerializer(many=True)},
    )
    @action(detail=False, methods=['get'], url_path='claimable',
            permission_classes=[IsAuthenticated, TenantAccessPermission])
    def claimable(self, request):
        """Group-eligible, unclaimed approvals — the 'available to claim' queue."""
        from Tracker.services.core.approval import claimable_approvals
        approvals = claimable_approvals(self.get_queryset(), request.user)

        page = self.paginate_queryset(approvals)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(approvals, many=True)
        return Response(serializer.data)

    @extend_schema(
        description=(
            "Claim a group-routed approval: self-assign as its approver so it "
            "moves from the group's shared queue into the caller's pending list."
        ),
        request=None,
        responses={200: ApprovalRequestSerializer},
    )
    @action(detail=True, methods=['post'], url_path='claim')
    def claim(self, request, pk=None):
        """Claim a group-routed approval (Accept → mine)."""
        # `respond_to_approval` enforced declaratively via action_permissions.
        # Group eligibility + already-claimed checks live in the service.
        from django.core.exceptions import PermissionDenied, ValidationError
        from Tracker.services.core.approval import claim_approval

        approval = self.get_object()
        try:
            claim_approval(approval, request.user)
        except PermissionDenied as e:
            return Response({'detail': str(e)}, status=status.HTTP_403_FORBIDDEN)
        except ValidationError as e:
            detail = e.messages[0] if getattr(e, 'messages', None) else str(e)
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

        approval.refresh_from_db()
        return Response(self.get_serializer(approval).data)


@extend_schema_view(
    list=extend_schema(
        description="List approval responses with filtering",
        parameters=[
            OpenApiParameter(name='approval_request', description='Filter by approval request ID',
                             required=False, type=int),
            OpenApiParameter(name='approver', description='Filter by approver user ID', required=False, type=int),
        ]
    ),
    retrieve=extend_schema(description="Retrieve a specific approval response"),
)
class ApprovalResponseViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ReadOnlyModelViewSet):
    """
    Approval responses: individual approver decisions with signature capture,
    identity verification, and delegation support.

    Read-only. A response is an e-signature, so it is only ever written by the gated
    ApprovalRequest `submit-response` action (or `delegate` here), which set the
    approver from the request and run the SoD checks. A direct POST used to accept
    any `approver` and `decision`, and the post_save signal then applied the decision
    to the content object — a forged signature with real effect.
    """
    queryset = ApprovalResponse.unscoped.all()
    serializer_class = ApprovalResponseSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['approval_request', 'approver', 'decision', 'verification_method']
    ordering_fields = ['decision_date', 'responded_at']
    ordering = ['-decision_date']
    action_permissions = {
        'delegate': ['respond_to_approval'],
    }
    # Delegating is a respond-type action by an approver, not creation
    # of an ApprovalResponse row in the CRUD sense — gate on
    # `respond_to_approval` alone, not POST→add_approvalresponse.
    crud_exempt_actions = {'delegate'}

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return ApprovalResponse.objects.none()

        # Apply tenant scoping first, then user-level filtering
        queryset = super().get_queryset()
        return queryset.select_related(
            'approval_request', 'approver', 'delegated_to'
        )

    # The action reads `delegatee_id` + `reason`, both required. Undeclared,
    # the body fell back to ApprovalResponseRequest (the whole response row),
    # so the real payload was rejected client-side and the call never left
    # the browser.
    @extend_schema(
        request=inline_serializer(
            name='ApprovalResponseDelegateRequest',
            fields={
                'delegatee_id': serializers.IntegerField(),
                'reason': serializers.CharField(),
            },
        ),
        responses={200: ApprovalResponseSerializer,
                   400: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT,
                   404: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='delegate')
    def delegate(self, request, pk=None):
        """Delegate this approval to another user"""
        # `respond_to_approval` enforced declaratively via action_permissions.
        # Per-instance ownership check (response.approver == user) remains
        # inline — it depends on the specific response row.
        response = self.get_object()

        # Check if user is the approver for this response
        if response.approver != request.user:
            return Response(
                {'detail': 'You can only delegate your own approval responses'},
                status=status.HTTP_403_FORBIDDEN
            )

        # Validate required fields
        delegatee_id = request.data.get('delegatee_id')
        reason = request.data.get('reason')

        if not delegatee_id or not reason:
            return Response(
                {'detail': 'delegatee_id and reason are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            # The one guarded path: the service looks the delegate up among this
            # tenant's working staff and checks they may take it (readable errors).
            response.delegate_to(delegatee_id, reason)
            return Response(ApprovalResponseSerializer(response).data)

        except Exception as e:
            return Response(
                {'detail': '; '.join(e.messages) if getattr(e, 'messages', None) else str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )


# ===== SCOPE VIEW =====

class ScopeView(viewsets.ViewSet):
    """
    Generic scope endpoint for querying related objects across the model graph.

    Solves the N+1 endpoint problem by allowing clients to compose queries
    for related data without creating custom endpoints for each use case.

    Usage:
        GET /api/scope/?root=orders:123&include=documents
        GET /api/scope/?root=orders:123&include=documents,annotations,stats
        GET /api/scope/?root=parttypes:45&include=documents&classification=public
    """
    permission_classes = [IsAuthenticated]

    # Registry of includable types with their model, serializer, and filters
    INCLUDABLES = {
        'documents': {
            'model': Documents,
            'serializer': DocumentsSerializer,
            'filters': ['classification'],
            'select_related': ['uploaded_by', 'approved_by', 'content_type'],
        },
    }

    # Models to exclude from traversal by default (audit/log tables that slow queries)
    # These are typically not needed for document/annotation lookups
    DEFAULT_EXCLUDE_MODELS = [
        'samplingauditlog',
        'steptransitionlog',
        'samplingtriggerstate',
    ]

    def _get_exclude_types(self):
        """Get model classes to exclude from traversal for performance."""
        from django.apps import apps
        exclude_types = []
        for model_name in self.DEFAULT_EXCLUDE_MODELS:
            try:
                model_class = apps.get_model('Tracker', model_name)
                exclude_types.append(model_class)
            except LookupError:
                pass  # Model doesn't exist, skip
        return exclude_types

    def _parse_root(self, root_param):
        """Parse root parameter like 'orders:123' into (model_class, object_id)."""
        from django.apps import apps

        if not root_param or ':' not in root_param:
            raise ValueError("root must be in format 'model:id' (e.g., 'orders:123')")

        model_name, raw_id = root_param.split(':', 1)

        try:
            model_class = apps.get_model('Tracker', model_name)
        except LookupError:
            raise ValueError(f"Unknown model: {model_name}")

        # The model's own primary key type: SecureModels use UUIDs, a few models ints.
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            obj_id = model_class._meta.pk.to_python(raw_id)
        except (DjangoValidationError, TypeError, ValueError):
            raise ValueError(f"Invalid object ID: {raw_id}")

        return model_class, obj_id

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name='root',
                description="Root object in format 'model:id' (e.g., 'orders:123')",
                required=True,
                type=str,
            ),
            OpenApiParameter(
                name='include',
                description="Comma-separated types: documents, stats",
                required=True,
                type=str,
            ),
            OpenApiParameter(
                name='direction',
                description="Traversal direction: 'down' (default) or 'up'",
                required=False,
                type=str,
            ),
            OpenApiParameter(
                name='classification',
                description="Filter documents by classification",
                required=False,
                type=str,
            ),
        ],
        responses={200: OpenApiResponse(description="Scoped query results")}
    )
    def list(self, request):
        """Query related objects across the model graph from a root object."""
        from Tracker.scope import related_to, count_descendants

        # Parse root
        root_param = request.query_params.get('root')
        if not root_param:
            return Response(
                {'detail': "root parameter required (e.g., 'orders:123')"},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            model_class, obj_id = self._parse_root(root_param)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        # Get root object with permission check. A model with no for_user (Tenant, User,
        # groups, roles, memberships) can't be a root: fetched unscoped, it told anyone
        # whether another tenant's record existed.
        if not hasattr(model_class.objects, 'for_user'):
            return Response({'detail': f'{model_class.__name__} is not a scope root.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            root_obj = model_class.objects.for_user(request.user).get(pk=obj_id)
        except model_class.DoesNotExist:
            return Response(
                {'detail': f'{model_class.__name__} {obj_id} not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Parse include
        include_param = request.query_params.get('include')
        if not include_param:
            return Response(
                {'detail': "include parameter required (e.g., 'documents')"},
                status=status.HTTP_400_BAD_REQUEST
            )

        include_types = [t.strip().lower() for t in include_param.split(',')]

        # Validate
        valid_types = list(self.INCLUDABLES.keys()) + ['stats']
        invalid = [t for t in include_types if t not in valid_types]
        if invalid:
            return Response(
                {'detail': f"Unknown types: {invalid}. Valid: {valid_types}"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Direction
        direction = request.query_params.get('direction', 'down')
        if direction not in ('down', 'up'):
            return Response(
                {'detail': "direction must be 'down' or 'up'"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Build response
        result = {}

        # Get exclude types for performance (skip audit/log tables)
        exclude_types = self._get_exclude_types()

        for include_type in include_types:
            if include_type == 'stats':
                result['stats'] = count_descendants(
                    root_obj, user=request.user, exclude_types=exclude_types
                )
                continue

            config = self.INCLUDABLES[include_type]
            model = config['model']
            serializer_class = config['serializer']

            # Get related objects (with exclusions for performance)
            queryset = related_to(
                model, root_obj,
                user=request.user,
                direction=direction,
                exclude_types=exclude_types
            )

            # Apply filters
            for filter_name in config.get('filters', []):
                filter_value = request.query_params.get(filter_name)
                if filter_value:
                    queryset = queryset.filter(**{filter_name: filter_value})

            # Optimize queries with select_related for FK fields
            select_related_fields = config.get('select_related', [])
            if select_related_fields:
                queryset = queryset.select_related(*select_related_fields)

            serializer = serializer_class(queryset, many=True, context={'request': request})
            result[include_type] = serializer.data

        return Response(result)


# ===== MEDIA SERVING FUNCTION =====

# Media path prefixes that are intentionally public — tenant branding shown
# pre-login (CurrentTenantView already exposes logo_url to anonymous callers).
# Everything else requires an authenticated, authorized request.
_PUBLIC_MEDIA_PREFIXES = ('tenant_logos/',)


def _authorize_media_path(request, rel_path):
    """Authorize a `/media/<rel_path>` read.

    The media endpoint serves raw bytes outside the ORM/permission layer, so
    we re-impose access control here by resolving the file back to its owning
    record and checking the requester against it:

    - Public branding prefixes (`tenant_logos/`) are open.
    - Superusers / SaaS-vendor staff may read any tenant's files (support),
      consistent with the rest of the system's staff bypass.
    - Documents (incl. generated reports stored as Documents) go through the
      full `for_user` gate (tenant + classification + export-control).
    - 3D models and material-lot certificates require tenant membership.
    - Any path not owned by a known record fails closed.
    """
    import posixpath
    raw = rel_path.replace('\\', '/')
    norm = posixpath.normpath(raw)
    # The path as written, or nothing: a '..' segment, an absolute path or one that
    # normalising changes would let the public prefix vouch for another file
    # (tenant_logos/../lot_certificates/coc.pdf was served signed out).
    if raw.startswith('/') or '..' in raw.split('/') or norm != raw:
        return False
    if any(norm.startswith(p) for p in _PUBLIC_MEDIA_PREFIXES):
        return True

    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser or user.is_staff:
        return True

    from Tracker.models import Documents, ThreeDModel, MaterialLot
    from Tracker.utils.tenant_context import tenant_context

    def can_reach(tenant):
        # An ACTIVE member (the one membership rule): a suspended one keeps no files.
        from Tracker.services.core.tenant_membership import user_is_tenant_member
        return tenant is not None and user_is_tenant_member(user, tenant)

    # Documents: full access gate (tenant + classification + export-control).
    # tenant-safe: cross-tenant lookup to resolve the file's owning record;
    # access is enforced immediately below via can_reach + Documents.for_user.
    doc = Documents.all_tenants.filter(file=norm).first()
    if doc is not None:
        if not can_reach(doc.tenant):
            return False
        # for_user resolves perms against _current_tenant; set it to the doc's
        # tenant so classification/relationship checks evaluate in the right
        # tenant rather than the user's home tenant.
        user._current_tenant = doc.tenant
        with tenant_context(doc.tenant_id):
            return Documents.objects.for_user(user).filter(pk=doc.pk).exists()

    # 3D models — tenant membership is the bar.
    # tenant-safe: cross-tenant lookup to resolve the file's owner; access is
    # enforced immediately below via can_reach(tenant).
    tm = ThreeDModel.all_tenants.filter(file=norm).first()
    if tm is not None:
        return can_reach(tm.tenant)

    # Material-lot certificates of conformance.
    # tenant-safe: cross-tenant lookup to resolve the file's owner; access is
    # enforced immediately below via can_reach(tenant).
    lot = MaterialLot.all_tenants.filter(certificate_of_conformance=norm).first()
    if lot is not None:
        return can_reach(lot.tenant)

    # Unowned / unknown path — fail closed.
    return False


@xframe_options_exempt
def serve_media_iframe_safe(request, path):
    """
    Serve media files (PDFs, images, 3D models, etc.) with iframe-safe headers.

    This function allows media files to be embedded in iframes from the frontend.
    It sets appropriate CSP and CORS headers based on FRONTEND_URL setting.

    Access control: this endpoint serves bytes outside the ORM/permission
    layer, so every request is authorized via `_authorize_media_path` (tenant +
    classification + export-control). `/media/` is tenant-exempt in middleware,
    but `request.user` is still set from the session by AuthenticationMiddleware,
    so cookie-authenticated iframe/img loads authorize correctly.
    """
    import mimetypes

    full_path = os.path.join(settings.MEDIA_ROOT, path)

    # Security: Prevent path traversal attacks
    # Resolve to absolute path and verify it's within MEDIA_ROOT
    real_path = os.path.realpath(full_path)
    media_root = os.path.realpath(settings.MEDIA_ROOT)
    if not real_path.startswith(media_root + os.sep) and real_path != media_root:
        raise Http404()

    # Authorize before disclosing existence — unauthorized reads 404.
    if not _authorize_media_path(request, path):
        raise Http404()

    if not os.path.exists(full_path):
        raise Http404()

    # Detect content type based on file extension
    content_type, _ = mimetypes.guess_type(full_path)

    # Handle special cases for 3D model files
    ext = os.path.splitext(full_path)[1].lower()
    if ext == '.glb':
        content_type = 'model/gltf-binary'
    elif ext == '.gltf':
        content_type = 'model/gltf+json'
    elif content_type is None:
        content_type = 'application/octet-stream'

    frontend_url = getattr(settings, 'FRONTEND_URL', 'http://localhost:5173')

    response = FileResponse(open(full_path, 'rb'), content_type=content_type)
    response["Content-Disposition"] = f'inline; filename="{os.path.basename(full_path)}"'
    response["Content-Security-Policy"] = f"frame-ancestors {frontend_url}"
    response["Access-Control-Allow-Origin"] = frontend_url
    response["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    response["Access-Control-Allow-Headers"] = "Content-Type"
    return response
