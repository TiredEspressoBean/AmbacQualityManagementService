# viewsets/mes_lite.py - MES Lite ViewSets (Manufacturing, Orders, Parts, Processes, Equipment)
from collections import Counter

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
import django_filters
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema_view, extend_schema, inline_serializer, OpenApiParameter, OpenApiTypes
from rest_framework import viewsets, status, filters, serializers
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter
from rest_framework.generics import ListAPIView
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from Tracker.models import part_status_meaning as status_meaning
from Tracker.serializers.fields import TenantScopedPrimaryKeyRelatedField
from Tracker.serializers.locations import MovePartsRequestSerializer, MovePartsResultSerializer
from Tracker.serializers.reman import core_scrap_fields, core_scrap_input
from Tracker.serializers.mes_standard import (
    AcceptIncompleteRequestSerializer, AcceptIncompleteResponseSerializer,
)

from Tracker.filters import PartFilter, OrderFilter
from Tracker.models import (
    # MES Lite models
    Orders, OrderLine, Parts, PartsStatus, PartSplitReason, WorkOrder, WorkOrderStatus, Steps, PartTypes, Processes,
    StepExecution, ProcessStatus, OutsideProcessShipment,
    # MES Standard models
    Equipments, EquipmentType,
    # Core models
    Documents,
    # Milestone models
    MilestoneTemplate, Milestone,
)
from Tracker.serializers.mes_lite import (
    PartHistoryPageSerializer,
    OrdersSerializer, OrderLineSerializer, CustomerOrderSerializer, PartsSerializer, PartSelectSerializer, CustomerPartsSerializer,
    WorkOrderSerializer, WorkOrderListSerializer,
    StepsSerializer, StepSerializer, PartTypesSerializer, PartTypeSourcingSerializer, PartTypeSelectSerializer, ProcessesSerializer,
    ProcessWithStepsSerializer, EquipmentsSerializer, EquipmentTypeSerializer,
    BulkAddPartsSerializer, BulkRemovePartsSerializer,
    StepAdvancementSerializer, BulkStepAdvancementSerializer,
    StepExecutionSerializer, StepExecutionCreateSerializer, GateDecisionSerializer,
    InFlightSerializer, StepExecutionListSerializer, WIPSummarySerializer,
    OutsideProcessShipmentSerializer, ReadyToShipGroupSerializer,
    # Digital Traveler serializers
    WorkOrderStepHistoryResponseSerializer, PartTravelerResponseSerializer,
)
from Tracker.serializers.qms import (
    StepSamplingRulesUpdateSerializer, StepWithResolvedRulesSerializer,
    QualityReportsSerializer, SamplePlanResponseSerializer,
    RecordBulkRequestSerializer, RecordUnitsRequestSerializer,
)
from Tracker.services.mes import outside_process
from Tracker.services.mes.lifecycle import override_summary
from Tracker.serializers.dms import DocumentsSerializer
from .core import ListMetadataMixin, VersionedLikeTheAPIImport, with_int_pk_schema
from Tracker.serializers.csv_import import (
    OrderLineCSVImportSerializer, PriorityReasonImport, WorkOrderImport,
    create_import_serializer_for_model,
)
from .base import TenantScopedMixin
from .mixins import CSVImportMixin, DataExportMixin, SecondPersonMixin, StartGateMixin, VersionHistoryMixin

# Note: Most viewsets can now use CSVImportMixin and DataExportMixin for automatic
# CSV import/export based on model introspection. Just add the mixins to get:
#   - GET /import-template/ - Download import template
#   - POST /import/ - Import data from CSV/Excel
#   - GET /export/ - Export filtered data to CSV/Excel


# ===== ORDERS VIEWSETS =====

class TrackerOrderViewSet(TenantScopedMixin, viewsets.ReadOnlyModelViewSet):
    """
    Customer-facing read-only order tracking endpoint.

    Security:
    - Read-only: customers cannot create, update, or delete orders
    - Filtered by SecureManager.for_user(): customers only see their own orders
    - Limited fields via CustomerOrderSerializer: no internal data exposed

    Use /api/Orders/ for full CRUD operations (staff only).
    """
    queryset = Orders.unscoped.all()
    serializer_class = CustomerOrderSerializer
    pagination_class = LimitOffsetPagination
    # The order number is what people read and type (/orders/ORD-2024-0042); the
    # page looks the order up by it within what the caller may see.
    filterset_fields = ['order_number']

    # Inviting a viewer is not order creation: without the exemption,
    # POST /invite/ would demand add_orders (POST → add_{model}), which
    # customers rightly lack. Gate on add_orderviewer instead — row scoping
    # is already enforced by get_object() over the for_user()-filtered
    # queryset, so customers can only invite to orders they can reach.
    crud_exempt_actions = {'invite_viewer'}
    action_permissions = {
        'invite_viewer': ['add_orderviewer'],
    }

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Orders.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        # A stable order, newest first: limit/offset over an unordered queryset could
        # repeat or skip orders as the Tracker scrolled.
        return (qs.select_related('current_milestone__template')
                .prefetch_related('orderviewer_set__user')
                .order_by('-created_at', '-id'))

    @extend_schema(
        request=inline_serializer(
            name="InviteViewerInput",
            fields={"email": serializers.EmailField()}
        ),
        responses={
            201: inline_serializer(
                name="InviteViewerResponse",
                fields={
                    "status": serializers.CharField(),
                    "email": serializers.EmailField(),
                    "invitation_id": serializers.IntegerField(allow_null=True),
                    "user_created": serializers.BooleanField(),
                }
            ),
            400: inline_serializer(name="InviteError", fields={"detail": serializers.CharField()}),
        }
    )
    @action(detail=True, methods=['post'], url_path='invite')
    def invite_viewer(self, request, pk=None):
        """
        Invite someone to view this order.

        Works for both staff and customers who have access to the order.
        Creates user if doesn't exist, sends invitation email via Celery.
        """
        from django.utils import timezone
        from django.contrib.auth import get_user_model
        from Tracker.models.core import UserInvitation
        from Tracker.services.core.user import add_user_to_tenant_group
        from Tracker.email_notifications import send_invitation_email

        User = get_user_model()
        order = self.get_object()  # Already filtered by for_user()

        email = request.data.get('email', '').strip().lower()
        if not email:
            return Response({"detail": "Email is required"}, status=status.HTTP_400_BAD_REQUEST)

        # Rate limit: max 10 viewers per order
        if order.viewers.count() >= 10:
            return Response(
                {"detail": "Maximum viewers (10) reached for this order"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # An existing account is reused only if it's a member here; any other account
        # with this email is refused (one account per email — never a second one, and
        # never another organisation's person quietly added to this order).
        from Tracker.services.core.tenant_membership import tenant_user_q
        from Tracker.services.core.user import email_refusal
        existing_user = User.objects.filter(  # tenant-safe: membership filter
            tenant_user_q(self.tenant), email__iexact=email).order_by("pk").first()
        refusal = email_refusal(email) if existing_user is None else None
        if refusal:
            return Response({"detail": refusal}, status=status.HTTP_400_BAD_REQUEST)
        if existing_user:
            if order.customer == existing_user or order.viewers.filter(id=existing_user.id).exists():
                return Response(
                    {"detail": "This user already has access to this order"},
                    status=status.HTTP_400_BAD_REQUEST
                )

        # Get or create user
        user_created = False
        if existing_user:
            user = existing_user
        else:
            from Tracker.models import TenantGroup
            customer_group = TenantGroup.objects.filter(  # tenant-safe: explicit tenant filter
                tenant=self.tenant, preset_key='customer').first()
            if customer_group is None:
                return Response({"detail": "This organisation has no Customer role to give a new "
                                           "viewer. An administrator can add it from the presets."},
                                status=status.HTTP_400_BAD_REQUEST)
            # A customer's person: a PORTAL user under the order's company, active with
            # no password until they accept — as a staff invite is — so People shows a
            # pending invite. It was created INTERNAL with no company, read as Inactive
            # (Customer walk).
            user = User.objects.create(
                username=email,
                email=email,
                is_active=True,
                is_staff=False,
                user_type=User.UserType.PORTAL,
                parent_company=order.company,
                # The request tenant (the order's), not the inviter's home tenant: a
                # member working in another tenant put the portal user and its role in
                # their own (security hotfix 12/17).
                tenant=self.tenant,
            )
            user.set_unusable_password()  # the invitation sets it on accept
            user.save(update_fields=["password"])
            # The customer role is the Customer PRESET (its key) — never a group found by
            # name, which anyone may rename to "Customer" (or delete). Checked above.
            add_user_to_tenant_group(user, customer_group, tenant=self.tenant, granted_by=request.user)
            user_created = True

        # Add as viewer
        order.viewers.add(user)

        # Create and send invitation if user needs to activate
        invitation_id = None
        if user_created or (not user.is_active) or (
                user.last_login is None and not user.has_usable_password()):
            # The same link rule as every invitation (sign_in): an order invite reaches the
            # portal account it just made; any other account is its home organisation's.
            # A pending one is reused only if it would work when used.
            from Tracker.services.core.sign_in import (
                create_invitation, invitation_link_refusal, live_pending_invitation)
            pending = live_pending_invitation(user)
            refusal = invitation_link_refusal(user, issuer=request.user, tenant=self.tenant)
            if pending and not refusal:
                invitation_id = pending.id
            elif not refusal:
                invitation = create_invitation(user, invited_by=request.user)
                invitation_id = invitation.id
                send_invitation_email(invitation.id, immediate=False)

        return Response({
            "status": "invited",
            "email": email,
            "invitation_id": invitation_id,
            "user_created": user_created,
        }, status=status.HTTP_201_CREATED)


@extend_schema(
    parameters=[
        OpenApiParameter(
            name='order_id',
            type=OpenApiTypes.UUID,
            location=OpenApiParameter.PATH,
            description='UUID of the order to get parts for'
        ),
    ]
)
class PartsByOrderView(ListAPIView):
    # Class-level queryset for drf-spectacular introspection; real
    # filtering in get_queryset.
    queryset = Parts.all_tenants.none()
    serializer_class = PartsSerializer
    pagination_class = LimitOffsetPagination

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Parts.all_tenants.none()

        order_id = self.kwargs["order_id"]
        # Use SecureManager for user filtering
        return Parts.objects.for_user(self.request.user).filter(order__id=order_id)


def _status_action_fields():
    """The body of a part status action. Fresh field instances per serializer: a field
    object is bound to the first serializer that uses it, so one shared dict left the
    others with no body in the schema."""
    return {"ids": serializers.ListField(child=serializers.UUIDField()),
            "reason": serializers.CharField()}


@extend_schema_view(list=extend_schema(parameters=[
    OpenApiParameter(name='ordering', description='Which field to order by, prepend "-" for descending.',
                     required=False, type=str), ]))
@extend_schema(parameters=[
    OpenApiParameter(name='status__in', description='Filter by multiple status values.', required=False,
                     type={'type': 'array', 'items': {'type': 'string'}},
                     style='form', explode=True, )])
class PartsViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                   SecondPersonMixin, viewsets.ModelViewSet):
    """
    Parts CRUD with CSV import/export support.

    Import/Export endpoints (auto-configured from model):
    - GET /import-template/ - Download import template (CSV or Excel)
    - POST /import/ - Import data from CSV/Excel file
    - GET /export/ - Export filtered data to CSV/Excel
    """
    queryset = Parts.unscoped.all()
    serializer_class = PartsSerializer
    pagination_class = LimitOffsetPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, filters.SearchFilter]
    filterset_class = PartFilter
    ordering_fields = ['created_at', 'ERP_id', 'part_status']
    ordering = ['-created_at']
    search_fields = ["ERP_id", "order__name", "work_order__ERP_id", "step__name", "part_type__name", "part_status", ]

    # 4a — resolving a MANUAL decision-point branch is manager/lead-gated, and
    # isn't "creating a part" (so it's CRUD-exempt; the action perm is the gate).
    # split_from_lot / rejoin_to_lot likewise MODIFY a part's cohort membership, so they
    # are gated by change_parts (below) rather than the POST→add_parts default — splitting
    # or rejoining a part is not "creating" one. CRUD-exempt so add_parts doesn't also apply.
    crud_exempt_actions = {'resolve_decision', 'split_from_lot', 'rejoin_to_lot', 'move',
                           'release_reservation'}
    action_permissions = {
        'split_from_lot': ['change_parts'],
        'rejoin_to_lot': ['change_parts'],
        'move': ['change_parts'],
        # The part's history spans the audit log of every record about it.
        'history': ['view_logentry'],
        # Whoever may reserve a harvested part (accepting it to inventory) may release
        # it (doc audit 2026-11-17: the refusal said "release the reservation first"
        # and nothing could).
        'release_reservation': ['accept_component'],
        # Hand status changes, each its own action (services/mes/part_status). Scrap is
        # QA-level, as the screen always gated it; anyone who works parts may hold one,
        # a lead releases it; a correction is a lead's.
        'scrap': ['change_ncr'],
        'hold': ['change_parts'],
        'release': ['clear_workorder_hold'],
        'correct_status': ['correct_part_status'],
        # Force advance: a lead's, gated like any advance (ruling 2026-11-30). The
        # single-part increment is the same move (batch 61, 15).
        'bulk_increment': ['force_advance_part'],
        # Pushing a named lot on is a lead's decision, on record with a reason (N14) —
        # it moves units whose work wasn't recorded, as a force advance does.
        'advance_lot': ['force_advance_part'],
        'increment': ['force_advance_part'],
    }

    @extend_schema(request=None, responses={200: dict},
                   description="Free a harvested part reserved to its core into general stock "
                               "— the customer's arrangement changed after receipt.")
    @action(detail=True, methods=['post'], url_path='release_reservation')
    def release_reservation(self, request, pk=None):
        from Tracker.services.reman.reservation import is_reserved, release_reservation
        part = self.get_object()
        if not is_reserved(part):
            return Response({'detail': f"{part.ERP_id} isn't reserved."},
                            status=status.HTTP_400_BAD_REQUEST)
        release_reservation(part, request.user)
        return Response({'id': str(part.id), 'reserved_for_core': None})

    @extend_schema(request=MovePartsRequestSerializer, responses=MovePartsResultSerializer,
                   description="Move serialised units to a location, recorded. All or nothing.")
    @action(detail=False, methods=['post'], url_path='move')
    def move(self, request):
        from Tracker.services.mes.locations import move_parts
        req = MovePartsRequestSerializer(data=request.data)
        req.is_valid(raise_exception=True)
        # The units this user may see, not deleted ones (a deleted unit was movable).
        parts = list(Parts.objects.for_user(request.user).filter(  # tenant-safe: for_user + request context
            pk__in=req.validated_data['part_ids'], archived=False))
        try:
            n = move_parts(request.tenant, parts, to=req.validated_data['to'], user=request.user,
                           reason=req.validated_data['reason'])
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'moved': n})

    # `resolve_step_decision` lives in `cosign_actions`, not
    # `action_permissions`, for the same reason FPI buy-off does: an operator
    # meets a MANUAL decision point *at their station*, mid-run, with the part
    # physically stopped there — and lacks the perm. Before this, the runtime's
    # DecisionResolverPanel rendered them a sentence ("a manager or lead must
    # resolve this") and no affordance, so the only way forward was to find a
    # lead with their own terminal. A lead can now authenticate inline instead.
    #
    # This gate deserves the care more than most: `resolve_decision` calls
    # `advance_part_step(skip_gate_check=True)`, so the permission is the *only*
    # control on the routing choice. Attribution therefore has to follow the
    # lead who chose the branch, not the operator who was logged in.
    cosign_actions = {
        'resolve_decision': 'resolve_step_decision',
    }

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Parts.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        # Who is working the part now: its open execution's operator, in one query
        # rather than one per row (WO Control's Operator column read "—").
        from django.db.models import OuterRef, Subquery
        open_ex = (StepExecution.unscoped.open()  # tenant-safe: correlated to the outer scoped part
                   .filter(part=OuterRef('pk'), assigned_to__isnull=False)
                   .order_by('-visit_number'))
        qs = qs.annotate(
            _operator_first=Subquery(open_ex.values('assigned_to__first_name')[:1]),
            _operator_last=Subquery(open_ex.values('assigned_to__last_name')[:1]),
            _operator_username=Subquery(open_ex.values('assigned_to__username')[:1]),
        )
        return qs.select_related(
            'order', 'order__customer',
            'part_type',
            'step', 'step__part_type',
            'work_order', 'work_order__process',
            # The serializer reports the core role a part plays; read it on the same pass.
            'core_role',
            'customer_shipment',
        ).prefetch_related(
            # Quality info and step position read these per part; a 500-part WO Control
            # page ran ~6 queries a part without them (slow-page review 2026-12-02).
            'error_reports', 'work_order__process__process_steps',
        )

    @extend_schema(request=None, responses={200: dict})
    @action(detail=True, methods=["post"])
    def increment(self, request, pk=None):
        """
        Force-advance a part to its next step (force_advance_part, as bulk_increment).

        Never takes a routing decision: a decision step's branch is resolved where it is
        decided (resolve_step_decision) or from its QA result — a `decision` sent here
        let anyone pick a MANUAL branch (batch 61, 15).
        """
        part = self.get_object()

        try:
            result = part.increment_step(operator=request.user)
            return Response({
                "detail": f"Step {result}.",
                "result": result,
                "new_step_id": part.step.id if part.step else None,
                "new_step_name": part.step.name if part.step else None,
                "part_status": part.part_status,
            })
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        responses={200: inline_serializer(
            name="DecisionOptionsResponse",
            fields={
                "is_decision_point": serializers.BooleanField(),
                "decision_type": serializers.CharField(required=False, allow_blank=True),
                "default_branch": inline_serializer(
                    name="DecisionBranch", required=False, allow_null=True, fields={
                        "step_id": serializers.CharField(),
                        "step_name": serializers.CharField(),
                    }),
                "alternate_branch": inline_serializer(
                    name="DecisionAlternateBranch", required=False, allow_null=True, fields={
                        "step_id": serializers.CharField(),
                        "step_name": serializers.CharField(),
                    }),
                "qa_suggested": serializers.CharField(required=False, allow_null=True),
                # Reman checks with Repair nodes (services/reman/repair_routing): the
                # repairs offered here, and the hold the unit meets leaving now.
                "repair_branches": inline_serializer(
                    name="RepairBranch", many=True, required=False, fields={
                        "step_id": serializers.CharField(),
                        "step_name": serializers.CharField(),
                        "code": serializers.CharField(),
                        "code_name": serializers.CharField(),
                        "pre_approved": serializers.BooleanField(),
                        "needed": serializers.BooleanField(),
                        "approved": serializers.BooleanField(),
                    }),
                "repair_hold": serializers.CharField(required=False, allow_null=True),
                "repair_core_id": serializers.UUIDField(required=False, allow_null=True),
                "repair_customer_unit": serializers.BooleanField(required=False),
            },
        )},
    )
    @action(detail=True, methods=["get"], url_path="decision_options")
    def decision_options(self, request, pk=None):
        """4a — decision-point metadata for the operator runtime resolver.

        Tells the runtime whether this part's current step is a decision
        point, its `decision_type`, and the resolved DEFAULT/ALTERNATE branch
        targets so it can label 'pass → X' / 'fail/rework → Y'. For QA_RESULT
        it also returns the QualityReport-suggested branch (those route
        automatically; no manual pick)."""
        from Tracker.models.mes_lite import EdgeType

        from Tracker.services.reman.repair_routing import repair_options

        part = self.get_object()
        step = part.step
        repairs = (repair_options(part, step) if step is not None else
                   {'branches': [], 'hold': None, 'core_id': None, 'customer_unit': False})
        repair_fields = {
            "repair_branches": repairs['branches'],
            "repair_hold": repairs['hold'],
            "repair_core_id": repairs['core_id'],
            "repair_customer_unit": repairs['customer_unit'],
        }
        if step is None or not step.is_decision_point:
            return Response({"is_decision_point": False, **repair_fields})

        def branch(edge_type):
            to_step = part._get_edge(step, edge_type)
            return {"step_id": str(to_step.id), "step_name": to_step.name} if to_step else None

        qa_suggested = None
        if step.decision_type == 'QA_RESULT':
            # This visit's verdict — the worst of its live reports — by the rule routing
            # reads (visit_verdict): the suggestion is where the unit goes.
            from Tracker.models import StepExecution
            from Tracker.services.qms.quality_report import visit_verdict
            ex = StepExecution.get_current_execution(part)
            qa_suggested, _ = visit_verdict(
                part, step, ex if ex is not None and ex.step_id == step.id else None)

        return Response({
            "is_decision_point": True,
            "decision_type": step.decision_type,
            "default_branch": branch(EdgeType.DEFAULT),
            "alternate_branch": branch(EdgeType.ALTERNATE),
            "qa_suggested": qa_suggested,
            **repair_fields,
        })

    @extend_schema(
        responses={200: inline_serializer(
            name="ReworkStatusResponse",
            fields={
                "total_rework_count": serializers.IntegerField(),
                "current_step_name": serializers.CharField(allow_null=True),
                "max_visits": serializers.IntegerField(allow_null=True),
                "current_visits": serializers.IntegerField(),
                "remaining": serializers.IntegerField(allow_null=True),
                "at_limit": serializers.BooleanField(),
                "escalation_step_name": serializers.CharField(allow_null=True),
            },
        )},
    )
    @action(detail=True, methods=["get"], url_path="rework_status")
    def rework_status(self, request, pk=None):
        """4b — rework-cycle visibility.

        Reports the part's cumulative rework count and, when its current step
        carries a visit cap (`max_visits`), how many visits it's used, how many
        remain, and the ESCALATION target it routes to once the cap is exceeded
        (engine-driven — `_check_cycle_limit`)."""
        from Tracker.models import StepExecution
        from Tracker.models.mes_lite import EdgeType, StepEdge

        part = self.get_object()
        step = part.step
        max_visits = getattr(step, 'max_visits', None) if step else None
        # The visit number is every visit; what's left is counted in attempts, as the cap
        # counts them — a "Needs repair" visit isn't one. (Counting attempts for both
        # read "Visit 0 of 2" on the visit that had just found a repair.)
        current_visits = StepExecution.get_visit_count(part, step) if step else 0
        attempts = StepExecution.get_attempt_count(part, step) if step else 0

        escalation_step_name = None
        if step and max_visits is not None:
            process = part.work_order.process if part.work_order else None
            if process:
                esc = StepEdge.objects.filter(
                    process=process, from_step=step, edge_type=EdgeType.ESCALATION,
                ).first()
                escalation_step_name = esc.to_step.name if esc and esc.to_step else None

        remaining = max(0, max_visits - attempts) if max_visits is not None else None
        return Response({
            "total_rework_count": part.total_rework_count or 0,
            "current_step_name": step.name if step else None,
            "max_visits": max_visits,
            "current_visits": current_visits,
            "remaining": remaining,
            "at_limit": max_visits is not None and attempts >= max_visits,
            "escalation_step_name": escalation_step_name,
        })

    def _resolve_decider(self, request):
        """Who is choosing the routing branch — the caller, or a cosigner?

        Returns ``(decider, error_response)``; exactly one is non-None. Mirrors
        `FPIRecordViewSet._resolve_signer`. Two routes in: the caller holds
        `resolve_step_decision` (a lead on their own terminal, e.g. from WO
        Control), or an authorized lead authenticates inline with
        `cosign_email` / `cosign_password` at the operator's station.
        """
        if request.user.has_tenant_perm('resolve_step_decision'):
            return request.user, None

        cosigner, err = self.verify_second_person(
            request,
            permission='resolve_step_decision',
            throttle_prefix='decision_cosign_fail',
            code_prefix='cosign',
            email_field='cosign_email',
            password_field='cosign_password',
            messages={
                'auth_failed': 'Sign-off failed - check the email and password.',
                'self': 'The person resolving the decision must be different '
                        'from the person logged in.',
                'not_permitted': 'That user is not authorized to resolve a '
                                 'routing decision.',
            },
        )
        if err is not None:
            return None, self.second_person_error_response(err)
        if cosigner is None:
            # No credentials at all. `permissions.py` only admits a caller
            # without the perm this far when they claimed a cosigner, so this is
            # the belt-and-braces path.
            return None, Response(
                {'detail': 'A manager or lead must resolve this decision. Ask '
                           'one to sign here.',
                 'code': 'cosign_required'},
                status=status.HTTP_403_FORBIDDEN)
        return cosigner, None

    @extend_schema(
        request=inline_serializer(
            name="ResolveDecisionInput",
            fields={
                "decision": serializers.CharField(
                    help_text="Branch to route along: 'DEFAULT'/'PASS' or 'ALTERNATE'/'FAIL'."
                ),
                "cosign_email": serializers.CharField(
                    required=False, allow_blank=True,
                    help_text="Email of an authorized lead resolving this at the "
                              "operator's station (when the caller lacks "
                              "resolve_step_decision).",
                ),
                "cosign_password": serializers.CharField(
                    required=False, allow_blank=True,
                    help_text="That person's password. Verified inline; they are "
                              "never logged in, and the routing choice is "
                              "attributed to them.",
                ),
            },
        ),
        responses={200: dict},
    )
    @action(detail=True, methods=["post"], url_path="resolve_decision")
    def resolve_decision(self, request, pk=None):
        """4a — manager/lead resolves a MANUAL decision-point step by choosing
        the routing branch. Gated by `resolve_step_decision`, which an operator
        at the station may satisfy by having a lead co-sign inline. QA_RESULT
        points route automatically from the QualityReport and don't use this."""
        from django.core.exceptions import ValidationError as DjangoValidationError
        from Tracker.services.mes.parts import advance_part_step

        part = self.get_object()
        step = part.step
        if step is None or not step.is_decision_point:
            return Response(
                {"detail": "This step is not a decision point."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if step.decision_type != 'MANUAL':
            return Response(
                {"detail": "Only MANUAL decision points are resolved here; "
                           "QA_RESULT routes from the inspection result."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        decision = (request.data.get("decision") or "").upper()
        if decision not in ("DEFAULT", "ALTERNATE", "PASS", "FAIL"):
            return Response(
                {"detail": "decision must be 'DEFAULT'/'PASS' or 'ALTERNATE'/'FAIL'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # After the cheap validation, so a mistyped branch name can't burn a
        # co-sign throttle slot, and before any mutation.
        decider, err = self._resolve_decider(request)
        if err is not None:
            return err

        try:
            # The manual decision is authoritative — a manager/lead has explicitly
            # chosen the branch, so bypass the per-part advancement gate. Otherwise
            # the gate's pass-oriented checks (QA signoff, FPI) would paradoxically
            # block routing a FAILED part to its rework branch. The
            # `resolve_step_decision` permission is the control here.
            #
            # In a transaction so the visit-number lock advance_part_step takes
            # (get_visit_count_for_update) is held through the StepExecution insert.
            with transaction.atomic():
                result = advance_part_step(
                    part, operator=request.user, decision_result=decision, skip_gate_check=True,
                    # Authority and labor separate under a co-signature: the
                    # operator (request.user) performed the move and keeps the
                    # work; the transition log records them as `operator` and
                    # the co-signing lead as `authorized_by`. Identical to
                    # before when nobody co-signed (authorized_by is null).
                    decided_by=decider,
                )
        except (ValueError, DjangoValidationError) as e:
            msg = "; ".join(e.messages) if isinstance(e, DjangoValidationError) else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            "result": result,
            "new_step_id": str(part.step.id) if part.step else None,
            "new_step_name": part.step.name if part.step else None,
            "part_status": part.part_status,
            # Echo the authorizer so a co-signed resolution can be confirmed on
            # screen ("Routed to Rework — resolved by Tom Barnes"). Equals the
            # caller on the ordinary path.
            "decided_by": decider.get_full_name() or decider.username,
        })

    @extend_schema(
        responses=inline_serializer(name="PartSamplingDecision", many=True, fields={
            "id": serializers.CharField(),
            "timestamp": serializers.DateTimeField(),
            "selected": serializers.BooleanField(),
            "summary": serializers.CharField(),
            "ruleset_type": serializers.CharField(),
            "ruleset_name": serializers.CharField(allow_null=True),
            "rule_type": serializers.CharField(allow_null=True),
        }),
        description=("Every sampling decision logged for this part, newest first, with why: "
                     "the rule that selected or excluded it, or that no rule in the ruleset "
                     "chose it. Visibility follows the part."))
    @action(detail=True, methods=["get"], url_path="sampling-decisions", pagination_class=None,
            filter_backends=[])
    def sampling_decisions(self, request, pk=None):
        from Tracker.services.mes.sampling import part_sampling_decisions
        return Response(part_sampling_decisions(self.get_object()))

    @extend_schema(
        responses=inline_serializer('PartBlockers', fields={
            'step_execution': serializers.UUIDField(allow_null=True),
            'step_name': serializers.CharField(allow_null=True),
            'blockers': inline_serializer('PartBlocker', many=True, fields={
                'message': serializers.CharField(),
                'code': serializers.CharField(help_text="The gate's stable code (services/mes/gates.GateCode)."),
                'block_type': serializers.CharField(allow_null=True),
                'bypassed': serializers.BooleanField(),
                'request_id': serializers.UUIDField(allow_null=True),
                'request_status': serializers.CharField(allow_null=True),
                'request_reason': serializers.CharField(allow_null=True),
            }),
        }),
        description=("What holds the part at its current step, each blocker with the bypass "
                     "that could clear it (block_type, null if none can) and any request made."))
    @action(detail=True, methods=["get"], url_path="blockers", pagination_class=None,
            filter_backends=[])
    def blockers(self, request, pk=None):
        from Tracker.services.mes.step_override import part_blockers
        result = part_blockers(self.get_object())
        return Response(result or {'step_execution': None, 'step_name': None, 'blockers': []})

    @extend_schema(
        parameters=[
            OpenApiParameter(name='limit', type=int, required=False),
            OpenApiParameter(name='offset', type=int, required=False),
        ],
        responses={200: PartHistoryPageSerializer},
        description=("The serial's history, newest first: the audit log of the part and of "
                     "every record about it (step executions, measurements, material draws, "
                     "quality reports, dispositions, overrides), derived on read."))
    @action(detail=True, methods=["get"], url_path="history", pagination_class=None,
            filter_backends=[])
    def history(self, request, pk=None):
        from dataclasses import asdict
        from Tracker.services.mes.part_history import part_history
        try:
            limit = max(1, min(int(request.query_params.get('limit', 50)), 200))
            offset = max(0, int(request.query_params.get('offset', 0)))
        except ValueError:
            return Response({'detail': 'limit and offset must be integers.'}, status=400)
        total, rows = part_history(self.get_object(), limit=limit, offset=offset)
        return Response(PartHistoryPageSerializer(
            {'count': total, 'results': [asdict(r) for r in rows]}).data)

    @extend_schema(
        description="Check if part can be rolled back to previous step",
        responses={200: dict}
    )
    @action(detail=True, methods=["get"], url_path="can-rollback")
    def can_rollback(self, request, pk=None):
        """
        Check if this part can be rolled back to its previous step.

        Returns whether rollback is allowed, any blocking reason,
        and whether supervisor approval is required.
        """
        part = self.get_object()
        can_rollback, message, requires_approval = part.can_rollback_step(request.user)

        return Response({
            "can_rollback": can_rollback,
            "message": message,
            "requires_approval": requires_approval,
            "current_step": part.step.name if part.step else None,
            "undo_window_minutes": getattr(part.step, 'undo_window_minutes', 15) if part.step else None,
        })

    @extend_schema(
        description="Roll back part to previous step (configurable per step)",
        request={"application/json": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "Justification for rollback (required if approval needed)"},
            "override_id": {"type": "string", "format": "uuid", "description": "Pre-approved override ID"}
        }}},
        responses={
            # Two distinct success arms. 202 was undeclared, so the client had
            # no schema for the case that actually matters -- the one where the
            # step needs supervisor approval before the rollback happens.
            200: inline_serializer(
                name="PartRollbackDone",
                fields={
                    "detail": serializers.CharField(),
                    "success": serializers.BooleanField(),
                    "new_step_id": serializers.UUIDField(allow_null=True),
                    "new_step_name": serializers.CharField(allow_null=True),
                    "part_status": serializers.CharField(),
                },
            ),
            202: inline_serializer(
                name="PartRollbackPendingApproval",
                fields={
                    "detail": serializers.CharField(),
                    "success": serializers.BooleanField(),
                    "requires_approval": serializers.BooleanField(),
                    "previous_step_name": serializers.CharField(allow_null=True),
                },
            ),
            400: {"description": "Rollback not permitted (outside undo window, no previous step, …)"},
        }
    )
    @action(detail=True, methods=["post"])
    def rollback(self, request, pk=None):
        """
        Roll back part to previous step.

        Respects per-step configuration:
        - undo_window_minutes: Time window during which rollback is allowed
        - rollback_requires_approval: Whether supervisor approval is required

        If approval is required and no override_id is provided, a rollback request
        is created and must be approved before the actual rollback can occur.
        """
        part = self.get_object()
        reason = request.data.get('reason', '')
        override_id = request.data.get('override_id')

        try:
            result = part.rollback_step(
                operator=request.user,
                reason=reason,
                override_id=override_id
            )

            if result['success']:
                return Response({
                    "detail": result['message'],
                    "success": True,
                    "new_step_id": result['previous_step'].id if result.get('previous_step') else None,
                    "new_step_name": result['previous_step'].name if result.get('previous_step') else None,
                    "part_status": part.part_status,
                })
            else:
                # Rollback request submitted, awaiting approval
                return Response({
                    "detail": result['message'],
                    "success": False,
                    "requires_approval": True,
                    "previous_step_name": result['previous_step'].name if result.get('previous_step') else None,
                }, status=status.HTTP_202_ACCEPTED)

        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        description="Lightweight endpoint for dropdown/combobox selections",
        # pagination_class=None on the action below, so many=True generates a
        # plain array rather than this viewset's pagination envelope -- which is
        # what the handler actually returns. Same pattern as
        # integrations.catalog.
        responses={200: PartSelectSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def select(self, request):
        """Return lightweight part data for dropdown selections."""
        queryset = self.filter_queryset(self.get_queryset()).select_related('part_type')
        serializer = PartSelectSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        request=inline_serializer(
            name="PartsBulkIncrementInput",
            fields={"ids": serializers.ListField(child=serializers.UUIDField())},
        ),
        responses={200: inline_serializer(
            name="BulkResultResponse",
            fields={"results": serializers.ListField(child=serializers.DictField())},
        )},
        description="Advance each listed part one step. Per-id errors captured.",
    )
    @action(detail=False, methods=["post"], url_path="bulk_increment")
    def bulk_increment(self, request):
        from Tracker.services.mes.parts import bulk_increment as svc
        ids = request.data.get("ids") or []
        if not isinstance(ids, list):
            return Response({"detail": "ids must be a list"}, status=status.HTTP_400_BAD_REQUEST)
        results = svc(tenant_id=self.tenant.id if self.tenant else None,
                      part_ids=ids, operator=request.user)
        return Response({"results": [r.to_dict() for r in results]})

    @extend_schema(
        request=inline_serializer(
            name="AdvanceLotInput",
            fields={
                "work_order_id": serializers.UUIDField(),
                "step_id": serializers.UUIDField(),
                "reason": serializers.CharField(help_text="Why the lot is pushed on — recorded on each move."),
            },
        ),
        responses={200: inline_serializer(
            name="AdvanceLotResponse",
            fields={
                "status": serializers.CharField(),
                "reason": serializers.CharField(required=False, allow_blank=True),
                "parts_advanced": serializers.ListField(child=serializers.CharField()),
                "blockers_by_part": serializers.DictField(),
                "split_parts_advanced": serializers.ListField(child=serializers.CharField()),
                "split_parts_blocked": serializers.DictField(),
            },
        )},
    )
    @action(detail=False, methods=["post"], url_path="advance_lot")
    def advance_lot(self, request):
        """
        POST /api/Parts/advance_lot/

        Lot-cohesion advancement: evaluate every non-split part at
        (work_order_id, step_id) and advance them as a cohort when the
        gate clears for all of them. Split parts at the same (WO, Step)
        each advance independently when their own gate clears.

        Body: { "work_order_id": "<uuid>", "step_id": "<uuid>", "reason": "..." }

        A lead's push (force_advance_part), with a reason: it acts for every unit of the
        lot, so units whose work at the step wasn't recorded move on too, each move
        recorded with who and why (N14). Every other gate still applies.
        """
        from Tracker.services.mes.advancement import LOT, try_advance_lot
        wo_id = request.data.get("work_order_id")
        step_id = request.data.get("step_id")
        reason = (request.data.get("reason") or "").strip()
        if not wo_id or not step_id:
            return Response(
                {"detail": "work_order_id and step_id are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not reason:
            return Response({"detail": "Say why the lot is pushed on."},
                            status=status.HTTP_400_BAD_REQUEST)
        result = try_advance_lot(
            work_order_id=wo_id,
            step_id=step_id,
            tenant_id=self.tenant.id if self.tenant else None,
            operator=request.user,
            acting_part_id=LOT,
            reason=reason,
        )
        return Response({
            "status": result.status,
            "reason": result.reason,
            "parts_advanced": result.parts_advanced,
            "blockers_by_part": result.blockers_by_part,
            "split_parts_advanced": result.split_parts_advanced,
            "split_parts_blocked": result.split_parts_blocked,
        })

    @staticmethod
    def _call_qa_for_a_held_part(part):
        """A quarantined part held at its step when the operator tried to complete it:
        call QA as a quarantined start does (the andon's part_quarantined route, once an
        hour per part). Never raises — the operator's answer doesn't depend on it."""
        try:
            from Tracker.services.mes.andon import call_for
            from Tracker.services.mes.gates import Blocker, GateCode
            from Tracker.services.qms.nonconformance import nonconformance_hold
            why = nonconformance_hold(part)
            if why:
                # cause "held": it's a Complete held at the step, not a refused start.
                call_for([Blocker(GateCode.PART_QUARANTINED, why, cause='held', part=part,
                                  step=part.step, work_order=part.work_order)], part.tenant_id)
        except Exception:  # noqa: BLE001
            import logging
            logging.getLogger(__name__).exception("held part: could not call QA for %s", part.pk)

    @extend_schema(
        request=None,
        responses={200: inline_serializer(
            name="CompleteStepResponse",
            fields={
                "status": serializers.CharField(),
                "reason": serializers.CharField(required=False, allow_blank=True),
                "parts_advanced": serializers.ListField(child=serializers.CharField()),
                "blockers_by_part": serializers.DictField(),
                "split_parts_advanced": serializers.ListField(child=serializers.CharField()),
                "split_parts_blocked": serializers.DictField(),
            },
        )},
    )
    @action(detail=True, methods=["post"], url_path="complete_step")
    def complete_step(self, request, pk=None):
        """
        POST /api/Parts/{id}/complete_step/

        Operator "I'm done with this step for this part" — THE canonical
        advancement trigger. Synchronously runs the gate via
        `try_advance_lot` for this part's (work_order, step) and returns
        the result inline.

        If this part's gate clears AND it's the last cohort sibling to
        clear, the whole cohort advances. If this part is split, it
        advances solo. Bounded synchronous cascade through pass-through
        steps walks forward in the same request.

        Response shape matches the advance_lot action — the operator
        sees parts_advanced / blockers_by_part / etc. in the same
        request that triggered the gate.
        """
        from Tracker.services.mes.advancement import try_advance_lot

        part = self.get_object()
        if not part.work_order_id or not part.step_id:
            return Response(
                {"detail": "Part has no work_order or step; can't advance."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = try_advance_lot(
            work_order_id=str(part.work_order_id),
            step_id=str(part.step_id),
            tenant_id=str(part.tenant_id),
            operator=request.user,
            acting_part_id=str(part.pk),
        )
        reason = result.reason
        if result.status == "blocked" and str(part.pk) in (result.blockers_by_part or {}):
            self._call_qa_for_a_held_part(part)
        waiting_on = [pid for pid in (result.blockers_by_part or {}) if pid != str(part.pk)]
        if (result.status == "blocked" and not reason and waiting_on
                and str(part.pk) not in (result.blockers_by_part or {})):
            # This unit is done; the lot moves together. Say so, by serial — the
            # response used to be blocked with an empty reason, and the operator couldn't
            # tell whether the step had been recorded (Operator walk 2026-10-20).
            serials = list(Parts.objects.filter(pk__in=waiting_on)  # tenant-safe: .objects auto-scopes
                           .order_by("ERP_id").values_list("ERP_id", flat=True))
            shown = ", ".join(serials[:3]) + (f" and {len(serials) - 3} more" if len(serials) > 3 else "")
            reason = (f"{part.ERP_id} is recorded. It moves on with its lot once {shown} "
                      f"{'is' if len(serials) == 1 else 'are'} done.")
        return Response({
            "status": result.status,
            "reason": reason,
            "parts_advanced": result.parts_advanced,
            "blockers_by_part": result.blockers_by_part,
            "split_parts_advanced": result.split_parts_advanced,
            "split_parts_blocked": result.split_parts_blocked,
        })

    @extend_schema(
        request=inline_serializer(
            name="PartsBulkRollbackInput",
            fields={
                "ids": serializers.ListField(child=serializers.UUIDField()),
                "reason": serializers.CharField(required=False, allow_blank=True),
                "override_id": serializers.UUIDField(required=False, allow_null=True),
            },
        ),
        responses={200: inline_serializer(
            name="BulkRollbackResponse",
            fields={"results": serializers.ListField(child=serializers.DictField())},
        )},
    )
    @action(detail=False, methods=["post"], url_path="bulk_rollback")
    def bulk_rollback(self, request):
        from Tracker.services.mes.parts import bulk_rollback as svc
        ids = request.data.get("ids") or []
        if not isinstance(ids, list):
            return Response({"detail": "ids must be a list"}, status=status.HTTP_400_BAD_REQUEST)
        # No way out of a terminal status here, staff or not (2026-11-30): a finished or
        # scrapped unit changes through its own action.
        results = svc(
            tenant_id=self.tenant.id if self.tenant else None,
            part_ids=ids,
            operator=request.user,
            reason=request.data.get("reason", "") or "",
            override_id=request.data.get("override_id"),
        )
        return Response({"results": [r.to_dict() for r in results]})

    @extend_schema(
        request=inline_serializer(
            name="PartsSplitFromLotInput",
            fields={
                "reason": serializers.ChoiceField(choices=PartSplitReason.choices),
                "rework_target_step_id": serializers.UUIDField(required=False, allow_null=True),
                "notes": serializers.CharField(required=False, allow_blank=True),
            },
        ),
        responses={200: inline_serializer(
            name="PartsSplitFromLotResponse",
            fields={
                "part_id": serializers.CharField(),
                "reason": serializers.CharField(),
                "moved_to_step_id": serializers.CharField(allow_null=True),
                "already_split": serializers.BooleanField(),
            },
        )},
    )
    @action(detail=True, methods=["post"], url_path="split_from_lot")
    def split_from_lot(self, request, pk=None):
        """
        POST /api/Parts/{id}/split_from_lot/

        Pull this part off its WorkOrder cohort so it advances solo.
        Quarantine, rework, and scrap all flow through this endpoint
        (see PartSplitReason: Send to rework and Split selection; scrap and quarantine are
        refused, they have their own actions). Body:
            { "reason": "rework", "rework_target_step_id": "<uuid?>",
              "notes": "<optional>" }
        """
        from django.core.exceptions import ValidationError
        from Tracker.services.mes.splits import split_part_from_lot
        from Tracker.models import Steps

        part = self.get_object()
        reason = request.data.get("reason")
        if not reason:
            return Response({"detail": "reason is required"},
                            status=status.HTTP_400_BAD_REQUEST)

        target_step = None
        target_id = request.data.get("rework_target_step_id")
        if target_id:
            target_step = Steps.objects.filter(id=target_id).first()  # tenant-safe: .objects auto-scopes
            if target_step is None:
                return Response({"detail": "rework_target_step_id not found"},
                                status=status.HTTP_400_BAD_REQUEST)

        # A held unit doesn't move, by a split or anything else, until Release (ruling
        # 2026-11-30) — checked before Send to rework files its failure.
        from Tracker.services.mes.parts import is_held_by_hand, on_hold_refusal
        if is_held_by_hand(part):
            return Response({"detail": on_hold_refusal(part)}, status=status.HTTP_400_BAD_REQUEST)

        # Scrap and quarantine are status changes with their own actions (user rulings
        # 2026-11-30): a split-scrap took change_parts and no reason past Scrap's
        # change_ncr gate, and a split-quarantine held a unit with no NCR to release it.
        if reason == PartSplitReason.SCRAP:
            return Response({"detail": "Scrap it with Scrap…, which records why."},
                            status=status.HTTP_400_BAD_REQUEST)
        if reason == PartSplitReason.QUARANTINE:
            return Response({"detail": "Raise an NCR to hold it; the NCR's decision moves it."},
                            status=status.HTTP_400_BAD_REQUEST)

        notes = (request.data.get("notes") or "").strip()
        if reason == "rework" and not notes:
            # Sending a part to rework is a nonconformance: say why (user 2026-10-21).
            return Response({"detail": "Say why the part is going to rework."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            from django.db import transaction
            with transaction.atomic():
                if reason == "rework":
                    # The report and disposition QA sees — joining QA's own if they got
                    # there first. Rework that comes FROM a disposition doesn't come
                    # through here (route_part_to_rework_if_needed calls the service).
                    from Tracker.services.qms.disposition import record_operator_rework
                    operator_rework = record_operator_rework(part, request.user, notes)
                result = split_part_from_lot(
                    part=part,
                    reason=reason,
                    user=request.user,
                    rework_target_step=target_step,
                    notes=notes,
                )
                if reason == "rework":
                    from Tracker.services.qms.disposition import note_moved
                    note_moved(operator_rework)   # its effect: where the split left it
        except ValidationError as e:
            msg = "; ".join(e.messages) if getattr(e, "messages", None) else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "part_id": result.part_id,
            "reason": result.reason,
            "moved_to_step_id": result.moved_to_step_id,
            "already_split": result.already_split,
        })

    @extend_schema(
        request=inline_serializer(
            name="PartsRejoinToLotInput",
            fields={"notes": serializers.CharField(required=False, allow_blank=True)},
        ),
        responses={200: inline_serializer(
            name="PartsRejoinToLotResponse",
            fields={
                "part_id": serializers.CharField(),
                "rejoined": serializers.BooleanField(),
                "prior_reason": serializers.CharField(allow_null=True),
            },
        )},
    )
    @action(detail=True, methods=["post"], url_path="rejoin_to_lot")
    def rejoin_to_lot(self, request, pk=None):
        """
        POST /api/Parts/{id}/rejoin_to_lot/

        Re-converge a previously-split part back into its WorkOrder cohort's flow —
        the inverse of split_from_lot. Requires a cohort sibling at the part's current
        step (you rejoin where your siblings are). The split genealogy
        (lot_split_reason / lot_split_at) is retained; rejoined_at is stamped.
        Body: { "notes": "<optional>" }
        """
        from django.core.exceptions import ValidationError
        from Tracker.services.mes.splits import rejoin_part_to_lot

        part = self.get_object()
        try:
            result = rejoin_part_to_lot(
                part=part,
                user=request.user,
                notes=request.data.get("notes") or "",
            )
        except ValidationError as e:
            msg = "; ".join(e.messages) if getattr(e, "messages", None) else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "part_id": result.part_id,
            "rejoined": result.rejoined,
            "prior_reason": result.prior_reason,
        })

    # A part's status changes by hand only through these actions, each recording its
    # reason (services/mes/part_status; user rulings 2026-11-30). The free
    # bulk_set_status, and its staff-only way out of a terminal status, are gone.
    _BULK_RESULT = inline_serializer(
        name="PartStatusActionResponse",
        fields={"results": serializers.ListField(child=serializers.DictField())})

    def _status_action(self, request, fn, **extra):
        ids = request.data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return Response({"detail": "ids (list) is required"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            results = fn(self.tenant.id if self.tenant else None, ids,
                         reason=request.data.get("reason"), user=request.user, **extra)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"results": [r.to_dict() for r in results]})

    @extend_schema(request=inline_serializer(name="PartsScrapInput", fields={
                       **_status_action_fields(), **core_scrap_fields()}),
                   responses={200: _BULK_RESULT},
                   description="Scrap parts, with the reason recorded on each. An open disposition "
                               "decides instead. A core among them needs scrap_reason_category, and "
                               "on an order that requires destruction the destruction record.")
    @action(detail=False, methods=["post"], url_path="scrap")
    def scrap(self, request):
        from Tracker.services.mes.part_status import scrap_parts
        return self._status_action(request, scrap_parts, core_scrap=core_scrap_input(request.data))

    @extend_schema(request=inline_serializer(name="PartsHoldInput", fields=_status_action_fields()),
                   responses={200: _BULK_RESULT},
                   description="Put parts on hold, with the reason recorded on each.")
    @action(detail=False, methods=["post"], url_path="hold")
    def hold(self, request):
        from Tracker.services.mes.part_status import hold_parts
        return self._status_action(request, hold_parts)

    @extend_schema(request=inline_serializer(name="PartsReleaseInput", fields=_status_action_fields()),
                   responses={200: _BULK_RESULT},
                   description="Release held parts to the status they had before the hold, with the reason recorded.")
    @action(detail=False, methods=["post"], url_path="release")
    def release(self, request):
        from Tracker.services.mes.part_status import release_parts
        return self._status_action(request, release_parts)

    @extend_schema(request=inline_serializer(name="PartsCorrectStatusInput", fields={
                       **_status_action_fields(),
                       "status": serializers.ChoiceField(choices=PartsStatus.choices)}),
                   responses={200: _BULK_RESULT},
                   description="A lead's correction of a wrong status, between pending, in progress, "
                               "in stock and awaiting pickup (or to cancelled), with the reason recorded.")
    @action(detail=False, methods=["post"], url_path="correct_status")
    def correct_status(self, request):
        from Tracker.services.mes.part_status import correct_status
        return self._status_action(request, lambda t, ids, **kw: correct_status(
            t, ids, request.data.get("status"), **kw))

    @extend_schema(
        responses={200: PartTravelerResponseSerializer},
        description="Get full traveler history for a part showing what happened at each step"
    )
    @action(detail=True, methods=['get'])
    def traveler(self, request, pk=None):
        """
        GET /api/Parts/{id}/traveler/

        Returns full step-by-step history for the part, including:
        - Timing (started/completed/duration)
        - Operator and approver info
        - Equipment used
        - Measurements taken
        - Defects found and dispositions
        - Materials consumed
        - Attachments
        """
        from Tracker.models import (
            ProcessStep, QualityReports, MeasurementResult, QuarantineDisposition,
            MaterialUsage, Documents, StepExecution, TimeEntry,
            BatchExecution, StepExecutionMeasurement,
        )
        from django.contrib.contenttypes.models import ContentType
        from django.db.models import Prefetch

        part = self.get_object()
        work_order = part.work_order
        process = work_order.process if work_order else None

        # Get ordered steps for this process
        ordered_steps = []
        if process:
            process_steps = ProcessStep.objects.filter(
                process=process
            ).select_related('step').order_by('order')
            ordered_steps = [(ps.step, ps.order) for ps in process_steps]

        # Get step executions for this part
        executions = StepExecution.objects.filter(
            part=part
        ).select_related('step', 'assigned_to', 'completed_by').order_by('entered_at')
        execution_map = {}  # step_id -> list of executions
        for ex in executions:
            if ex.step_id not in execution_map:
                execution_map[ex.step_id] = []
            execution_map[ex.step_id].append(ex)

        # Substep-completion counts per execution, in one query for the whole
        # part. The traveler row needs to say *whether* there is anything to
        # open before the client opens it — otherwise every step offers an
        # expander and most of them turn out empty — and a voided count so
        # retracted work is visible on the collapsed row instead of only to
        # someone who expands all twelve steps looking for it.
        from Tracker.models import SubstepCompletion
        completion_counts = {}  # step_execution_id -> [total, voided]
        for exec_id, voided in SubstepCompletion.objects.filter(
            step_execution__part=part,
        ).values_list('step_execution_id', 'is_voided'):
            entry = completion_counts.setdefault(exec_id, [0, 0])
            entry[0] += 1
            if voided:
                entry[1] += 1

        # BATCH-scope completions hang off a BatchExecution and have no
        # step_execution at all, so the per-part query above cannot see them.
        # Counted separately and folded into the same row totals: a shared
        # wash/heat-treat cycle's completion is work recorded at this step for
        # this part, even though the record belongs to the whole load.
        batch_completion_counts = {}  # batch_execution_id -> [total, voided]
        for batch_id, voided in SubstepCompletion.objects.filter(
            batch_execution__parts=part,
        ).values_list('batch_execution_id', 'is_voided'):
            entry = batch_completion_counts.setdefault(batch_id, [0, 0])
            entry[0] += 1
            if voided:
                entry[1] += 1

        # Get time entries for this part
        time_entries = TimeEntry.objects.filter(
            part=part
        ).select_related('user', 'approved_by').order_by('start_time')
        time_entry_map = {}  # step_id -> list of time entries
        for te in time_entries:
            if te.step_id:
                if te.step_id not in time_entry_map:
                    time_entry_map[te.step_id] = []
                time_entry_map[te.step_id].append(te)

        # Get quality reports for this part
        quality_reports = QualityReports.objects.filter(
            part=part
        ).select_related('step', 'detected_by', 'verified_by').prefetch_related(
            'measurements__definition', 'errors'
        )
        qr_map = {}  # step_id -> list of quality reports
        for qr in quality_reports:
            if qr.step_id:
                if qr.step_id not in qr_map:
                    qr_map[qr.step_id] = []
                qr_map[qr.step_id].append(qr)

        # Get dispositions for this part
        dispositions = QuarantineDisposition.objects.filter(
            part=part
        ).select_related('step')
        disposition_map = {}  # step_id -> list of dispositions
        for disp in dispositions:
            if disp.step_id:
                if disp.step_id not in disposition_map:
                    disposition_map[disp.step_id] = []
                disposition_map[disp.step_id].append(disp)

        # Equipment used for this part, per step: everything linked to each step
        # execution (StepExecutionEquipment, all roles — see plan #1). Items expose
        # `.equipment`.
        from Tracker.models.qms import StepExecutionEquipment
        equipment_map = {}  # step_id -> list of StepExecutionEquipment (each has .equipment)
        for link in StepExecutionEquipment.objects.filter(
            step_execution__part=part
        ).select_related('equipment', 'step_execution'):
            equipment_map.setdefault(link.step_execution.step_id, []).append(link)

        # Get material usage for this part
        material_usages = MaterialUsage.objects.filter(
            part=part
        ).select_related('lot', 'step')
        material_map = {}  # step_id -> list of materials
        for mu in material_usages:
            if mu.step_id:
                if mu.step_id not in material_map:
                    material_map[mu.step_id] = []
                material_map[mu.step_id].append(mu)

        # Get batch cycles this part rode in, grouped by step. A batch cycle's
        # readings and verdict belong to the whole load — surfaced here so the
        # traveler shows "this came from the cycle you shared with N parts"
        # without attributing a shared value to this one part. The cycle's readings are
        # the ones captured at its substeps; a logger trace posted against the load (no
        # substep, dozens a run) is process data for SPC, not a line per reading here.
        batches = BatchExecution.objects.filter(parts=part).prefetch_related(
            # Readings that stand (.counting()): a voided capture's reading is taken back.
            Prefetch('measurements', queryset=StepExecutionMeasurement.current.counting().filter(
                substep__isnull=False).select_related('measurement_definition')),
            'quality_reports', 'parts',
        )
        batch_map = {}  # step_id -> list of BatchExecution
        for b in batches:
            batch_map.setdefault(b.step_id, []).append(b)

        # Get attachments for this part and its steps
        part_ct = ContentType.objects.get_for_model(Parts)
        step_ct = ContentType.objects.get_for_model(Steps)
        qr_ct = ContentType.objects.get_for_model(QualityReports)

        # Part-level documents
        # tenant-safe: part/step/qr ids sourced from tenant-scoped objects; RLS enforced
        part_docs = Documents.objects.filter(
            content_type=part_ct,
            object_id=str(part.id)
        )

        # Step-level documents
        step_ids = [str(step.id) for step, _ in ordered_steps]
        # tenant-safe: step_ids sourced from tenant-scoped ordered_steps
        step_docs = Documents.objects.filter(
            content_type=step_ct,
            object_id__in=step_ids
        )

        # QR-level documents
        qr_ids = [str(qr.id) for qrs in qr_map.values() for qr in qrs]
        # tenant-safe: qr_ids sourced from tenant-scoped qr_map
        qr_docs = Documents.objects.filter(
            content_type=qr_ct,
            object_id__in=qr_ids
        ) if qr_ids else Documents.objects.none()

        # Build attachment map by step
        attachment_map = {}  # step_id -> list of docs
        for doc in step_docs:
            step_id_str = doc.object_id
            try:
                from uuid import UUID
                step_uuid = UUID(step_id_str)
                if step_uuid not in attachment_map:
                    attachment_map[step_uuid] = []
                attachment_map[step_uuid].append(doc)
            except ValueError:
                pass

        # Determine max step order reached
        current_step_order = -1
        if part.step:
            for step, order in ordered_steps:
                if step.id == part.step_id:
                    current_step_order = order
                    break

        # Build traveler entries
        traveler = []
        for step, order in ordered_steps:
            step_id = step.id
            step_execs = execution_map.get(step_id, [])
            step_time_entries = time_entry_map.get(step_id, [])
            step_qrs = qr_map.get(step_id, [])
            step_dispositions = disposition_map.get(step_id, [])
            step_equipment = equipment_map.get(step_id, [])
            step_materials = material_map.get(step_id, [])
            step_attachments = attachment_map.get(step_id, [])

            # Handle multiple visits (rework cycles)
            visit_count = len(step_execs) if step_execs else (1 if order <= current_step_order else 0)
            visit_number = visit_count if visit_count > 0 else 1

            # Determine status
            if part.step_id == step_id:
                step_status = 'IN_PROGRESS'
            elif step_execs and any(ex.status == 'COMPLETED' for ex in step_execs):
                step_status = 'COMPLETED'
            elif order < current_step_order:
                step_status = 'COMPLETED'
            elif step_execs and any(ex.status == 'SKIPPED' for ex in step_execs):
                step_status = 'SKIPPED'
            else:
                step_status = 'PENDING'

            # Get timing from executions or time entries
            started_at = None
            completed_at = None
            if step_execs:
                started_at = min((ex.entered_at for ex in step_execs if ex.entered_at), default=None)
                completed_at = max((ex.exited_at for ex in step_execs if ex.exited_at), default=None)
            elif step_time_entries:
                started_at = min((te.start_time for te in step_time_entries if te.start_time), default=None)
                completed_at = max((te.end_time for te in step_time_entries if te.end_time), default=None)

            duration_seconds = None
            if started_at and completed_at:
                duration_seconds = int((completed_at - started_at).total_seconds())

            # Get operator info
            operator = None
            if step_execs and step_execs[0].assigned_to:
                user = step_execs[0].assigned_to
                operator = {
                    'id': user.id,
                    'name': user.get_full_name() or user.username,
                    'employee_id': getattr(user, 'employee_id', None)
                }
            elif step_time_entries and step_time_entries[0].user:
                user = step_time_entries[0].user
                operator = {
                    'id': user.id,
                    'name': user.get_full_name() or user.username,
                    'employee_id': getattr(user, 'employee_id', None)
                }

            # Get approval info
            approved_by = None
            for te in step_time_entries:
                if te.approved and te.approved_by:
                    approved_by = {
                        'id': te.approved_by.id,
                        'name': te.approved_by.get_full_name() or te.approved_by.username,
                        'approved_at': te.approved_at
                    }
                    break

            # Build equipment list
            equipment_used = []
            seen_equipment = set()
            for eu in step_equipment:
                if eu.equipment and eu.equipment.id not in seen_equipment:
                    seen_equipment.add(eu.equipment.id)
                    equipment_used.append({
                        'id': eu.equipment.id,
                        'name': eu.equipment.name,
                        'role': eu.role,
                        'calibration_due': eu.equipment.calibration_due if hasattr(eu.equipment, 'calibration_due') else None
                    })

            # Build measurements list
            measurements = []
            for qr in step_qrs:
                for mr in qr.measurements.all():
                    measurements.append({
                        'definition_id': mr.definition.id if mr.definition else None,
                        'label': mr.definition.label if mr.definition else 'Unknown',
                        'nominal': mr.definition.nominal if mr.definition else None,
                        'upper_tol': mr.definition.upper_tol if mr.definition else None,
                        'lower_tol': mr.definition.lower_tol if mr.definition else None,
                        'actual_value': mr.value_numeric,
                        'unit': mr.definition.unit if mr.definition else '',
                        'passed': mr.is_within_spec,
                        'recorded_at': mr.created_at,
                        'recorded_by': mr.created_by.get_full_name() if mr.created_by else None
                    })

            # Determine quality status
            # FAIL over REPAIR over PASS: a step that found planned repair work says so,
            # in its own colour, rather than reading as a clean pass or a failure.
            quality_status = None
            for qr in step_qrs:
                if qr.status == 'FAIL':
                    quality_status = 'FAIL'
                    break
                elif qr.status == 'REPAIR':
                    quality_status = 'REPAIR'
                elif qr.status == 'PASS' and quality_status is None:
                    quality_status = 'PASS'

            # Build defects list
            defects_found = []
            for qr in step_qrs:
                if qr.status == 'FAIL':
                    for error in qr.errors.all():
                        # Find disposition for this defect
                        disp_type = None
                        for disp in step_dispositions:
                            if qr in disp.quality_reports.all():
                                disp_type = disp.disposition_type
                                break
                        defects_found.append({
                            'error_type_id': error.id if hasattr(error, 'id') else None,
                            'error_name': error.error_name if hasattr(error, 'error_name') else str(error),
                            'severity': getattr(error, 'severity', None),
                            'disposition': disp_type
                        })

            # Build materials list
            materials_used = []
            for mu in step_materials:
                # item_name covers both kinds of lot (bulk Material, or a part type).
                # This read `material_type`, which is NULL on every bulk-material lot;
                # `hasattr` is always true, so the 'Unknown' fallback never fired, the
                # field went out as null, and the generated client rejected the whole
                # traveler — taking the step history and its void action with it.
                material_name = (mu.lot.item_name if mu.lot else '') or 'Unknown'
                lot_number = mu.lot.lot_number if mu.lot else None
                materials_used.append({
                    'material_name': material_name,
                    'lot_number': lot_number,
                    'quantity': mu.qty_consumed
                })

            # Build attachments list
            attachments = []
            for doc in step_attachments:
                attachments.append({
                    'id': doc.id,
                    'file_name': doc.file_name,
                    'file_url': doc.file.url if doc.file else '',
                    'uploaded_at': doc.upload_date,
                    'classification': doc.classification
                })

            # Build batch-cycle list — cycles this part shared at this step.
            batch_cycles = []
            for b in batch_map.get(step_id, []):
                b_measurements = []
                for m in b.measurements.all():
                    d = m.measurement_definition
                    b_measurements.append({
                        'label': d.label if d else 'Unknown',
                        'nominal': d.nominal if d else None,
                        'upper_tol': d.upper_tol if d else None,
                        'lower_tol': d.lower_tol if d else None,
                        'unit': d.unit if d else '',
                        'actual_value': float(m.value) if m.value is not None else None,
                        'passed': m.is_within_spec,
                        'recorded_at': m.recorded_at,
                    })
                # Verdict from any batch inspection report on the cycle.
                b_status = None
                for qr in b.quality_reports.all():
                    if qr.status == 'FAIL':
                        b_status = 'FAIL'
                        break
                    elif qr.status == 'PASS' and b_status != 'FAIL':
                        b_status = 'PASS'
                batch_cycles.append({
                    'batch_id': b.id,
                    'started_at': b.started_at,
                    'sealed_at': b.sealed_at,
                    'completed_at': b.completed_at,
                    'part_count': len(b.parts.all()),
                    'quality_status': b_status,
                    'measurements': b_measurements,
                })

            traveler.append({
                'step_id': step_id,
                'step_name': step.name,
                'step_order': order,
                # Plural, because a row is per-step and `visit_number` above is
                # a *count* of visits, not an index into one. Rework means
                # several executions collapse into this row, and the substep
                # completions hanging off them are what QA voids — so the UI
                # needs every id, not the latest. Ordered by visit so the
                # caller can tell the attempts apart.
                'step_execution_ids': [
                    str(ex.id)
                    for ex in sorted(step_execs, key=lambda e: e.visit_number or 0)
                ],
                # Per-part and batch-scope completions counted together — the
                # row offers one expander covering both, since to the reader
                # they are all "what was recorded at this step".
                'completion_count': (
                    sum(completion_counts.get(ex.id, (0, 0))[0] for ex in step_execs)
                    + sum(
                        batch_completion_counts.get(b.id, (0, 0))[0]
                        for b in batch_map.get(step_id, [])
                    )
                ),
                'voided_completion_count': (
                    sum(completion_counts.get(ex.id, (0, 0))[1] for ex in step_execs)
                    + sum(
                        batch_completion_counts.get(b.id, (0, 0))[1]
                        for b in batch_map.get(step_id, [])
                    )
                ),
                'visit_number': visit_number,
                'status': step_status,
                'started_at': started_at,
                'completed_at': completed_at,
                'duration_seconds': duration_seconds,
                'operator': operator,
                'approved_by': approved_by,
                'equipment_used': equipment_used,
                'measurements': measurements,
                'quality_status': quality_status,
                'defects_found': defects_found,
                'materials_used': materials_used,
                'attachments': attachments,
                'batch_cycles': batch_cycles,
                # Supervisor overrides of the training gate, one per visit that had
                # one — shown on the row itself, since it is the competence evidence.
                'training_overrides': [
                    o for o in (override_summary(ex) for ex in
                                sorted(step_execs, key=lambda e: e.visit_number or 0))
                    if o is not None
                ],
            })

        return Response({
            'part_id': part.id,
            'part_erp_id': part.ERP_id,
            'work_order_id': work_order.id if work_order else None,
            'process_name': process.name if process else None,
            'current_step_id': part.step_id,
            'current_step_name': part.step.name if part.step else None,
            'part_status': part.part_status,
            'traveler': traveler
        })


class OrderLineViewSet(TenantScopedMixin, CSVImportMixin, DataExportMixin, viewsets.ModelViewSet):
    """Demand lines on an order, and the action that turns one into work.

    Importable (Data Management, and the master workbook's Order Lines sheet), matched
    on order + line number — see OrderLineCSVImportSerializer."""

    queryset = OrderLine.unscoped.select_related('order', 'part_type')
    serializer_class = OrderLineSerializer
    csv_import_serializer = OrderLineCSVImportSerializer
    pagination_class = LimitOffsetPagination
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = {'order': ['exact'], 'status': ['exact'],
                        'part_type': ['exact'], 'due_date': ['exact', 'lte', 'gte']}
    ordering_fields = ['line_number', 'due_date', 'created_at']
    ordering = ['order', 'line_number']

    # Planning a line CREATES a work order — the CRUD default for a POST here would ask
    # for `add_orderline`, which is the permission to record what a customer asked for,
    # not the authority to commit capacity and material to it.
    action_permissions = {'plan': ['add_workorder']}
    crud_exempt_actions = {'plan'}

    # A line added, changed, cancelled or removed changes its order's demand: the order
    # reads its status again and the plan is out of date (order_line.line_changed).
    def perform_create(self, serializer):
        super().perform_create(serializer)
        from Tracker.services.mes.order_line import line_changed
        line_changed(serializer.instance, added=True)

    def perform_update(self, serializer):
        super().perform_update(serializer)
        from Tracker.services.mes.order_line import line_changed
        line_changed(serializer.instance)

    def perform_destroy(self, instance):
        super().perform_destroy(instance)
        from Tracker.services.mes.order_line import line_changed
        line_changed(instance)

    @extend_schema(
        request=inline_serializer(name='PlanOrderLineInput', fields={
            'quantity': serializers.IntegerField(
                required=False,
                help_text="Units to plan. Defaults to everything still unplanned."),
            'priority': serializers.IntegerField(required=False),
        }),
        responses={200: OpenApiTypes.OBJECT, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'])
    def plan(self, request, pk=None):
        """Create a work order covering this line's remaining demand.

        Returns 400 with the reason rather than guessing when the part type has no
        approved routing or several — releasing against the wrong one produces a
        correct-looking job that builds the wrong thing.
        """
        from Tracker.services.mes.order_line import CannotPlan, plan_order_line

        line = self.get_object()
        try:
            qty = request.data.get('quantity')
            wo = plan_order_line(
                line, user=request.user,
                quantity=int(qty) if qty not in (None, '') else None,
                priority=request.data.get('priority'),
            )
        except CannotPlan as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        line.refresh_from_db()
        return Response({
            'work_order_id': str(wo.id),
            'work_order_erp_id': wo.ERP_id,
            'quantity': wo.quantity,
            'remaining_quantity': line.remaining_quantity,
        })


class OrdersViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin, viewsets.ModelViewSet):
    """
    Orders CRUD with CSV import/export support.

    Import/Export endpoints (auto-configured from model):
    - GET /import-template/ - Download import template (CSV or Excel)
    - POST /import/ - Import data from CSV/Excel file
    - GET /export/ - Export filtered data to CSV/Excel
    """
    queryset = Orders.unscoped.all()
    serializer_class = OrdersSerializer
    pagination_class = LimitOffsetPagination

    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = OrderFilter
    ordering_fields = ["created_at", "order_status", "name", "estimated_completion"]
    ordering = ["-created_at"]
    search_fields = ["order_number", "name", "company__name", "customer__first_name", "customer__last_name"]

    # Taking parts off an order changes the order — it fell back to the POST default,
    # add_orders, which made it a creation right.
    action_permissions = {
        'bulk_remove_parts': ['change_orders'],
        # Advances every part at a step: a force advance, as Parts bulk_increment (batch 61, 15).
        'increment_parts_step': ['force_advance_part'],
    }
    crud_exempt_actions = {'bulk_remove_parts'}

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Orders.objects.none()

        # TenantScopedMixin.get_queryset() handles tenant scoping and for_user() filtering
        # (including archived filtering based on ?include_archived param)
        qs = super().get_queryset()
        return qs.select_related('customer', 'company', 'current_milestone__template')

    def get_filter_backends(self):
        # disable filters for specific actions
        if self.action == "step_distribution":
            return []
        return super().get_filter_backends()

    @extend_schema(parameters=[
        OpenApiParameter(name='archived', location=OpenApiParameter.QUERY, exclude=True),
        OpenApiParameter(name='company', location=OpenApiParameter.QUERY, exclude=True),
        OpenApiParameter(name='created_at__gte', location=OpenApiParameter.QUERY, exclude=True),
        OpenApiParameter(name='created_at__lte', location=OpenApiParameter.QUERY, exclude=True),
        OpenApiParameter(name='customer', location=OpenApiParameter.QUERY, exclude=True),
        OpenApiParameter(name='estimated_completion__gte', location=OpenApiParameter.QUERY, exclude=True),
        OpenApiParameter(name='estimated_completion__lte', location=OpenApiParameter.QUERY, exclude=True),
        OpenApiParameter(name='ordering', location=OpenApiParameter.QUERY, exclude=True),
        OpenApiParameter(name='status', location=OpenApiParameter.QUERY, exclude=True),
        OpenApiParameter(name='limit', location=OpenApiParameter.QUERY, required=False, type=int),
        OpenApiParameter(name='offset', location=OpenApiParameter.QUERY, required=False, type=int), ],
        responses=inline_serializer(name="StepDistributionResponse",
                                    fields={"id": serializers.UUIDField(), "count": serializers.IntegerField(),
                                            "name": serializers.CharField(), }, many=True))
    @action(detail=True, methods=['get'], url_path='step-distribution')
    def step_distribution(self, request, pk=None):
        order = self.get_object()
        # Use model method instead of manual logic
        result = order.get_step_distribution()
        paginated = self.paginate_queryset(result)
        return self.get_paginated_response(paginated)

    @extend_schema(request=inline_serializer(name="StepIncrementInput", fields={"step_id": serializers.UUIDField()}),
                   responses=inline_serializer(name="StepIncrementResponse",
                                               fields={"advanced": serializers.IntegerField(),
                                                       "total": serializers.IntegerField()}))
    @action(detail=True, methods=['post'], url_path='increment-step')
    def increment_parts_step(self, request, pk=None):
        step_id = request.data.get("step_id")

        if not step_id:
            return Response({"detail": "Missing step_id"}, status=status.HTTP_400_BAD_REQUEST)

        order = self.get_object()

        # Use model method for bulk step advancement
        serializer = BulkStepAdvancementSerializer(data={"step_id": step_id})
        serializer.is_valid(raise_exception=True)

        try:
            # Whoever moved the parts draws the step's material (bug 3, 2026-11-24):
            # advanced with nobody named, nothing was drawn and stock read high.
            result = order.bulk_increment_parts_at_step(step_id, operator=request.user)
            return Response(result, status=status.HTTP_200_OK)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(request=inline_serializer(name="BulkRemovePartsInput", fields={"ids": serializers.ListField(child=serializers.UUIDField())}),
                   responses={200: dict})
    @action(detail=True, methods=['post'], url_path='parts/bulk-remove')
    def bulk_remove_parts(self, request, pk=None):
        from Tracker.serializers import BulkSoftDeleteSerializer
        serializer = BulkSoftDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        from Tracker.services.mes.orders import remove_parts_from_order
        order = self.get_object()
        removed = remove_parts_from_order(order, serializer.validated_data['ids'])
        return Response({"removed": removed}, status=status.HTTP_200_OK)

    @extend_schema(
        request=inline_serializer(
            name="AddNoteInput",
            fields={
                "message": serializers.CharField(),
                "visibility": serializers.ChoiceField(choices=['VISIBLE', 'INTERNAL'], default='VISIBLE')
            }
        ),
        responses={200: OrdersSerializer}
    )
    @action(detail=True, methods=['post'], url_path='add-note')
    def add_note(self, request, pk=None):
        """Add a note to the order timeline."""
        order = self.get_object()

        message = request.data.get('message')
        visibility = request.data.get('visibility', 'VISIBLE')

        if not message:
            return Response({"detail": "Message is required"}, status=status.HTTP_400_BAD_REQUEST)

        if visibility not in ('VISIBLE', 'INTERNAL'):
            return Response({"detail": "Visibility must be 'VISIBLE' or 'INTERNAL'"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            order.add_note(request.user, message, visibility)
            order.save()
            return Response(OrdersSerializer(order, context={'request': request}).data)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        request=inline_serializer(
            name="SetMilestoneInput",
            fields={"milestone_id": serializers.UUIDField(allow_null=True)}
        ),
        responses={200: OrdersSerializer}
    )
    @action(detail=True, methods=['patch'], url_path='set-milestone')
    def set_milestone(self, request, pk=None):
        """
        Set the current business milestone for an order.

        Accepts {"milestone_id": "<uuid>"} or {"milestone_id": null} to clear.
        If the order has a HubSpot link with a mapped stage, this also triggers
        a push to HubSpot.
        """
        from Tracker.models import Milestone

        order = self.get_object()
        milestone_id = request.data.get('milestone_id')

        if milestone_id is None:
            order.current_milestone = None
            order.save(update_fields=['current_milestone'])
            return Response(OrdersSerializer(order, context={'request': request}).data)

        try:
            milestone = Milestone.objects.get(
                id=milestone_id,
                tenant=self.tenant,   # the request tenant, not the home one (hotfix 12/17)
            )
        except Milestone.DoesNotExist:
            return Response(
                {"detail": "Milestone not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        order.current_milestone = milestone
        order.save(update_fields=['current_milestone'])

        # If this order has a HubSpot link, update the link's stage
        # to the mapped stage (reverse direction) and trigger push
        hubspot_link = getattr(order, 'hubspot_link', None)
        if hubspot_link:
            from integrations.models.links.hubspot import HubSpotPipelineStage
            mapped_stage = HubSpotPipelineStage.objects.filter(
                integration=hubspot_link.integration,
                mapped_milestone=milestone,
            ).first()
            if mapped_stage:
                hubspot_link.current_stage = mapped_stage
                hubspot_link.save()  # triggers signal -> push to HubSpot

        return Response(OrdersSerializer(order, context={'request': request}).data)


# ===== MILESTONE VIEWSETS =====

class MilestoneTemplateViewSet(VersionHistoryMixin, TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD for milestone templates. Admin-only."""
    from Tracker.serializers.mes_lite import MilestoneTemplateSerializer, MilestoneTemplateListSerializer

    queryset = MilestoneTemplate.unscoped.all()
    serializer_class = MilestoneTemplateSerializer
    pagination_class = None

    def get_serializer_class(self):
        from Tracker.serializers.mes_lite import MilestoneTemplateSerializer
        # Always use full serializer (with nested milestones) since pagination is off
        # and the milestones editor needs the full data
        return MilestoneTemplateSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return MilestoneTemplate.objects.none()
        qs = super().get_queryset()
        if self.action == 'list':
            # Each revision is a row; the editor lists the templates in force. A
            # superseded revision is still reachable by id.
            qs = qs.filter(is_current_version=True)
        return qs.prefetch_related('milestones')

    def perform_create(self, serializer):
        serializer.save(tenant=self.tenant)   # the request tenant (hotfix 12/17)

    @extend_schema(
        description=(
            "Create a new revision of a MilestoneTemplate. "
            "Returns the new version with incremented version number. "
            "Milestone children are copied to the new version."
        ),
        request=inline_serializer(
            name="CreateMilestoneTemplateRevisionInput",
            fields={'change_description': serializers.CharField()},
        ),
        responses={201: None},
    )
    @action(detail=True, methods=['post'], url_path='revisions')
    def create_revision(self, request, pk=None):
        """Create a new version of this milestone template.

        PATCH routes content edits through create_new_version via the
        serializer's update() method. This endpoint is the explicit
        "create a new revision" path when callers want full control.
        Returns 201 with the new version.
        """
        from Tracker.services.mes.milestone_template import (
            create_new_milestone_template_version,
        )
        from Tracker.serializers.mes_lite import MilestoneTemplateSerializer

        template = self.get_object()
        change_description = request.data.get('change_description', '')

        try:
            new_version = create_new_milestone_template_version(
                template,
                user=request.user,
                change_description=change_description,
            )
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            MilestoneTemplateSerializer(new_version, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


# The one sheet milestone templates import from and export to: each row a milestone,
# its template named on every row (see services.mes.milestone_import). Export labels
# ARE the import column names, so an exported file imports back.
_MILESTONE_SHEET = [
    ('template__name', 'template'), ('display_order', 'display_order'), ('name', 'name'),
    ('customer_display_name', 'customer_display_name'), ('description', 'description'),
    ('is_active', 'is_active'),
]


def _milestone_template():
    from Tracker.services.template_generator import TemplateField, TemplateGenerator
    help_text = {
        'template': "The milestone template's name — on every row of its template",
        'display_order': "Position in the sequence (lower = earlier; blank = row order)",
        'customer_display_name': "The name customers see (blank = the name)",
        'is_active': "False for terminal milestones such as Closed or Cancelled",
    }
    required = {'template', 'name'}
    return TemplateGenerator(
        model_name="Milestones",
        description=("One row per milestone. The file is the COMPLETE milestone list for each "
                     "template it names; a changed template gets a new version."),
        fields=[TemplateField(col, required=col in required, description=help_text.get(col, ''))
                for _, col in _MILESTONE_SHEET])


class MilestoneViewSet(TenantScopedMixin, CSVImportMixin, DataExportMixin, viewsets.ModelViewSet):
    """CRUD for milestones within templates. Admin-only. Also milestone template
    import/export, one sheet of milestones."""
    from Tracker.serializers.mes_lite import MilestoneSerializer

    queryset = Milestone.unscoped.all()
    serializer_class = MilestoneSerializer
    pagination_class = None

    export_fields = [path for path, _ in _MILESTONE_SHEET]
    export_field_labels = {path: col for path, col in _MILESTONE_SHEET}
    export_extra_paths = frozenset({'template__name'})
    export_filename = 'milestones'
    csv_template_generator = _milestone_template()
    # The import runs through services.mes.milestone_import; this importer only gives
    # the template and preview their columns.
    csv_import_serializer = create_import_serializer_for_model(Milestone)

    def get_export_queryset(self):
        """The milestones of each current template only — older versions would put two
        versions of one template in the file."""
        return (super().get_export_queryset()
                .filter(archived=False, template__archived=False,
                        template__is_current_version=True)
                .order_by('template__name', 'display_order'))

    def _process_import_inline(self, rows, mode, serializer_class, tenant, user):
        """A template's milestones import together (services.mes.milestone_import)."""
        from Tracker.services.mes.milestone_import import import_milestone_rows
        with transaction.atomic():
            body = import_milestone_rows(rows, tenant=tenant, user=user,
                                         context=self.get_serializer_context())
        return Response(body, status=status.HTTP_207_MULTI_STATUS)

    def _queue_background_import(self, rows, mode, serializer_class, tenant, user):
        # Each template must land whole, so the file is imported inline however many
        # rows it has (the upload cap still applies).
        return self._process_import_inline(rows, mode, serializer_class, tenant, user)

    def get_serializer_class(self):
        from Tracker.serializers.mes_lite import MilestoneSerializer
        return MilestoneSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Milestone.objects.none()
        qs = super().get_queryset()
        # Optionally filter by template
        template_id = self.request.query_params.get('template')
        if template_id:
            qs = qs.filter(template_id=template_id)
        return qs.select_related('template')

    def perform_create(self, serializer):
        serializer.save(tenant=self.tenant)   # the request tenant (hotfix 12/17)


# ===== WORK ORDER VIEWSETS =====

class WorkOrderViewSet(TenantScopedMixin, SecondPersonMixin, ListMetadataMixin, CSVImportMixin,
                       DataExportMixin, viewsets.ModelViewSet):
    """
    Work Orders CRUD with CSV import/export support.

    Import/Export endpoints (auto-configured from model):
    - GET /import-template/ - Download import template (CSV or Excel)
    - POST /import/ - Import data from CSV/Excel file (small files immediate, large files queued)
    - GET /import-status/{task_id}/ - Check status of background import
    - GET /export/ - Export filtered data to CSV/Excel
    """
    queryset = WorkOrder.unscoped.all()
    serializer_class = WorkOrderSerializer
    pagination_class = LimitOffsetPagination
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    # Dict form so `expected_completion` gains range lookups alongside the
    # plain-equality fields. The home page's jobs-going-late blocks were already
    # sending `expected_completion__lte=<horizon>`; django-filter drops params it
    # does not declare, so the horizon was ignored and those blocks listed every
    # IN_PROGRESS order rather than the ones actually due soon. `exact` keeps the
    # existing bare parameter names working.
    filterset_fields = {
        "related_order": ["exact"],
        "workorder_status": ["exact"],
        "priority": ["exact"],
        "process": ["exact"],
        "expected_completion": ["exact", "lte", "gte", "lt", "gt", "isnull"],
    }
    ordering_fields = ["created_at", "expected_completion", "ERP_id", "workorder_status", "priority"]
    ordering = ["ERP_id"]
    search_fields = ["ERP_id", "related_order__name", "notes"]

    # Custom field mapping for legacy Excel headers
    csv_field_mapping = {
        "item": "part_type_erp_id",
        "wo_number": "ERP_id",
        "wo number": "ERP_id",
    }
    # The generated importer, plus the priority reason and the order line a job is for,
    # named by its number on the row's Related Order.
    csv_import_serializer = create_import_serializer_for_model(
        WorkOrder, base=WorkOrderImport,
        meta={'import_only_fields': ['order_line_number'],
              'import_column_help': {'order_line_number': (
                  "The line on the Related Order this job is for (its line number). "
                  "Pegs the job to the line, so the line shows as planned.")}})

    def get_csv_template_generator(self):
        """The model's columns plus `priority_reason`, beside `priority`: an import
        that changes priority needs a reason, as the edit form does."""
        import copy
        from Tracker.services.template_generator import TemplateField
        generator = copy.copy(super().get_csv_template_generator())
        reason = TemplateField(
            "priority_reason",
            description="Why the priority is changing. Required when a row changes an "
                        "existing work order's priority; not needed for a new one.")
        names = [f.name for f in generator.fields]
        at = names.index("priority") + 1 if "priority" in names else len(names)
        generator.fields = generator.fields[:at] + [reason] + generator.fields[at:]
        line = TemplateField(
            "order_line_number",
            description="The line on the Related Order this job is for (its line number).")
        names = [f.name for f in generator.fields]
        at = names.index("related_order") + 1 if "related_order" in names else len(names)
        generator.fields = generator.fields[:at] + [line] + generator.fields[at:]
        return generator

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return WorkOrder.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()

        # Optimize for list view - select related order, customer, company to avoid N+1
        if self.action == 'list':
            from django.db.models import Count, Q, Prefetch
            from Tracker.models import WorkOrderHold
            completed_statuses = status_meaning.COUNTS_COMPLETED
            # tenant-safe: used as a Prefetch on a tenant-scoped parent (WorkOrder)
            open_holds = WorkOrderHold.objects.open().select_related('placed_by')
            qs = qs.select_related(
                'related_order',
                'related_order__customer',
                'related_order__company',
            ).prefetch_related(
                Prefetch('holds', queryset=open_holds, to_attr='_open_holds_cache'),
            ).annotate(
                _completed_parts_count=Count(
                    'parts',
                    filter=Q(parts__part_status__in=completed_statuses),
                    distinct=True,
                ),
                _child_count=Count('child_workorders', distinct=True),
            )

        return qs

    # Release is an authorization act on an existing order, not a creation — gate it on
    # change_workorder and exempt it from the POST->add_workorder default so a planner
    # who may re-plan work but not raise it can still release.
    action_permissions = {
        # Releasing and un-releasing: release_workorder (user ruling 2026-11-16) — not
        # change_workorder, which operators hold.
        'release': ['release_workorder'],
        'unrelease': ['release_workorder'],
        'bulk_release': ['release_workorder'],
        # The planner's release inbox (and its workload advice) is release authority, not
        # a read every role holds — the Customer preset has view_workorder.
        'release_queue': ['release_workorder'],
        # Cancelling abandons a commitment and strands whatever is already on the
        # job. Exempt from the POST->add_workorder default, which every staff role
        # holds — without this an operator could cancel a work order.
        'cancel': ['cancel_workorder'],
        'short_close': ['cancel_workorder'],
        # Undoing a mistaken short-close is the same authority as making it.
        'reopen': ['cancel_workorder'],
        # Holding and resuming change an existing order (and are now the only way to
        # move it on or off hold — a status edit is refused). change_workorder is what
        # the work order page's Hold / Resume needed when they were a PATCH.
        'place_on_hold': ['change_workorder'],
        # Clearing a hold of any kind: leads and up, or anyone who may change the order
        # with one of them signed in (user rulings 2026-11-16) — checked in the action.
        'clear_hold': ['change_workorder'],
        'bulk_place_on_hold': ['change_workorder'],
        'bulk_clear_hold': ['clear_workorder_hold'],
    }
    crud_exempt_actions = {'release', 'unrelease', 'bulk_release', 'cancel', 'short_close', 'reopen',
                           'place_on_hold', 'clear_hold',
                           'bulk_place_on_hold', 'bulk_clear_hold'}

    def get_serializer_class(self):
        """Use lightweight serializer for list, full serializer for detail/create/update."""
        if self.action == 'list':
            return WorkOrderListSerializer
        return WorkOrderSerializer

    @action(detail=True, methods=['get'])
    def qa_summary(self, request, pk=None):
        """Get QA summary for work order."""
        work_order = self.get_object()

        from Tracker.services.qms.qa_status import needing_qa
        parts = work_order.parts.all()
        parts_needing_qa = needing_qa(parts)

        return Response({'work_order': self.get_serializer(work_order).data,
                         'parts_summary': {'total': parts.count(), 'needing_qa': parts_needing_qa.count(),
                                           # The table's, as parts_completed reads it (pattern search 12/17, 6).
                                           'completed': parts.filter(part_status__in=status_meaning.COUNTS_COMPLETED).count(),
                                           'quarantined': parts.filter(part_status='QUARANTINED').count(),
                                           'in_progress': parts.filter(part_status='IN_PROGRESS').count()},
                         'parts_needing_qa': PartsSerializer(parts_needing_qa, many=True,
                                                             context={'request': request}).data})

    @extend_schema(
        responses={
            200: inline_serializer(
                name='QADocumentsResponse',
                fields={
                    'work_order_documents': DocumentsSerializer(many=True),
                    'current_step_documents': DocumentsSerializer(many=True),
                    'part_type_documents': DocumentsSerializer(many=True),
                    'current_step_id': serializers.UUIDField(allow_null=True),
                    'parts_in_qa': serializers.IntegerField(),
                }
            )
        }
    )
    @action(detail=True, methods=['get'])
    def qa_documents(self, request, pk=None):
        """Get documents relevant to QA for this work order"""
        work_order = self.get_object()

        # Parts needing QA, to find the current step (qa_status.needing_qa, the one rule).
        from Tracker.services.qms.qa_status import needing_qa
        parts_needing_qa = needing_qa(work_order.parts.all()).select_related('step', 'part_type')

        if not parts_needing_qa.exists():
            return Response({'work_order_documents': [], 'current_step_documents': [], 'part_type_documents': [],
                             'current_step_id': None, 'parts_in_qa': 0})

        # Determine the most common step (current step)
        step_counts = Counter(part.step.id for part in parts_needing_qa if part.step)
        current_step_id = step_counts.most_common(1)[0][0] if step_counts else None
        current_step = None
        if current_step_id:
            current_step = parts_needing_qa.filter(step_id=current_step_id).first().step

        # Get part type (should be same for all parts in work order)
        part_type = parts_needing_qa.first().part_type if parts_needing_qa.exists() else None

        # Get content types
        work_order_ct = ContentType.objects.get_for_model(WorkOrder)
        step_ct = ContentType.objects.get_for_model(Steps) if current_step else None
        part_type_ct = ContentType.objects.get_for_model(PartTypes) if part_type else None

        # Get documents (filtered by user permissions). Link-aware: include
        # docs attached via a secondary DocumentLink, not just the primary GFK,
        # while preserving the for_user access scoping.
        from django.db.models import Q
        from Tracker.services.core.documents import linked_document_ids

        work_order_docs = Documents.objects.for_user(request.user).filter(
            Q(content_type=work_order_ct, object_id=str(work_order.id))
            | Q(id__in=linked_document_ids(work_order_ct, work_order.id))
        )

        current_step_docs = Documents.objects.none()
        if step_ct and current_step:
            current_step_docs = Documents.objects.for_user(request.user).filter(
                Q(content_type=step_ct, object_id=str(current_step.id))
                | Q(id__in=linked_document_ids(step_ct, current_step.id))
            )

        part_type_docs = Documents.objects.none()
        if part_type_ct and part_type:
            part_type_docs = Documents.objects.for_user(request.user).filter(
                Q(content_type=part_type_ct, object_id=str(part_type.id))
                | Q(id__in=linked_document_ids(part_type_ct, part_type.id))
            )

        # Serialize documents
        document_serializer = DocumentsSerializer

        return Response(
            {'work_order_documents': document_serializer(work_order_docs, many=True, context={'request': request}).data,
             'current_step_documents': document_serializer(current_step_docs, many=True,
                                                           context={'request': request}).data,
             'part_type_documents': document_serializer(part_type_docs, many=True, context={'request': request}).data,
             'current_step_id': current_step_id, 'parts_in_qa': parts_needing_qa.count()})

    @extend_schema(
        responses={200: WorkOrderStepHistoryResponseSerializer},
        description="Get step history summary for digital traveler display"
    )
    @action(detail=True, methods=['get'])
    def step_history(self, request, pk=None):
        """
        GET /api/WorkOrders/{id}/step_history/

        Returns lightweight step-level aggregates for the work order's process.
        Use /api/Parts/{id}/traveler/ for detailed part-level history.
        """
        from Tracker.models import (
            ProcessStep, QualityReports, MeasurementResult,
            MaterialUsage, Documents, StepExecution, TimeEntry
        )
        from django.contrib.contenttypes.models import ContentType
        from django.db.models import Count, Min, Max, Q

        work_order = self.get_object()

        # Get process and ordered steps
        process = work_order.process
        if not process:
            return Response({
                'work_order_id': work_order.id,
                'process_name': None,
                'total_parts': work_order.parts.count(),
                'step_history': []
            })

        # Get ordered steps for this process
        process_steps = ProcessStep.objects.filter(
            process=process
        ).select_related('step').order_by('order')

        # Build step order map
        ordered_steps = [(ps.step, ps.order) for ps in process_steps]

        # Get all parts for this work order
        parts = work_order.parts.all()
        total_parts = parts.count()

        # Get step IDs
        step_ids = [step.id for step, _ in ordered_steps]

        # Aggregate parts at each step
        parts_by_step = {}
        completed_by_step = {}
        # Map step_id -> its process order for "reached" computation
        order_by_step_id = {s.id: o for s, o in ordered_steps}
        # Count of parts whose *current* position is exactly this order
        # (COMPLETED parts contribute to a sentinel key that stands in for
        # "past the end"). We roll this into a running total below.
        parts_currently_at_order = {}
        completed_parts_count = 0
        # Parts physically out at a subcontract vendor, keyed by their current
        # step. Accumulated in this same O(parts) pass — no per-step query.
        at_supplier_by_step = {}
        for part in parts:
            # Through the route (the status table's PROGRESS_DONE): it reached every step.
            # Any other ended unit (scrapped, cancelled…) isn't at a step any more
            # (pattern search 12/17, 6: only COMPLETED was finished; the rest counted as
            # "at" the step they ended on).
            done = part.part_status in status_meaning.PROGRESS_DONE
            if part.part_status in status_meaning.ENDED and not done:
                continue
            if part.step_id and not done:
                parts_by_step[part.step_id] = parts_by_step.get(part.step_id, 0) + 1
                if part.part_status == 'AT_OUTSIDE_PROCESS':
                    at_supplier_by_step[part.step_id] = at_supplier_by_step.get(part.step_id, 0) + 1
            if done:
                # Completed parts count toward all steps they passed
                completed_by_step['__completed__'] = completed_by_step.get('__completed__', 0) + 1
                completed_parts_count += 1
            elif part.step_id and part.step_id in order_by_step_id:
                o = order_by_step_id[part.step_id]
                parts_currently_at_order[o] = parts_currently_at_order.get(o, 0) + 1

        # A part has "reached" step S when its current order >= S's order, OR
        # it's COMPLETED (reached every step). Compute per-order reached
        # counts once by iterating orders descending and accumulating —
        # avoids an O(steps * parts) pass at the render site.
        reached_by_order = {}
        running = completed_parts_count
        for _, order in sorted(ordered_steps, key=lambda x: x[1], reverse=True):
            running += parts_currently_at_order.get(order, 0)
            reached_by_order[order] = running

        # Get step executions for timing data
        executions = StepExecution.objects.filter(
            part__work_order=work_order,
            step_id__in=step_ids
        ).values('step_id').annotate(
            first_entered=Min('entered_at'),
            last_exited=Max('exited_at'),
        )
        execution_map = {e['step_id']: e for e in executions}

        # Get time entries for operator info
        time_entries = TimeEntry.objects.filter(
            work_order=work_order,
            step_id__in=step_ids
        ).select_related('user').order_by('start_time')
        operator_by_step = {}
        for te in time_entries:
            if te.step_id and te.step_id not in operator_by_step and te.user:
                operator_by_step[te.step_id] = te.user.get_full_name() or te.user.username

        # Get quality reports aggregated by step
        # Live reports: a voided capture's (superseded) or an archived one isn't a result
        # any more (reports hunt 2a, O1 sibling).
        # A customer return's receipt FAIL is a field failure, not the step's (of_process).
        qr_stats = QualityReports.objects.live().of_process().filter(
            part__work_order=work_order,
            step_id__in=step_ids,
        ).values('step_id').annotate(
            total=Count('id'),
            passed=Count('id', filter=Q(status='PASS')),
            failed=Count('id', filter=Q(status='FAIL')),
            repair=Count('id', filter=Q(status='REPAIR')),
        )
        qr_map = {q['step_id']: q for q in qr_stats}

        # Get measurement counts by step
        measurement_counts = MeasurementResult.objects.filter(
            report__part__work_order=work_order,
            report__step_id__in=step_ids,
            # live-report-ok: QualityReports.live's rule, across the FK.
            report__archived=False,
            report__superseded_at__isnull=True,
        ).values('report__step_id').annotate(count=Count('id'))
        measurement_map = {m['report__step_id']: m['count'] for m in measurement_counts}

        # Get defect counts (from quality reports with FAIL status)
        defect_counts = QualityReports.objects.live().of_process().filter(
            part__work_order=work_order,
            step_id__in=step_ids,
            status='FAIL',
        ).values('step_id').annotate(
            # Findings only: a rework's corrections aren't defects again (F3).
            count=Count('defects', filter=Q(defects__is_correction=False)))
        defect_map = {d['step_id']: d['count'] for d in defect_counts}

        # Get attachment counts
        step_ct = ContentType.objects.get_for_model(Steps)
        # tenant-safe: step_ids sourced from tenant-scoped work_order
        attachment_counts = Documents.objects.filter(
            content_type=step_ct,
            object_id__in=[str(s) for s in step_ids]
        ).values('object_id').annotate(count=Count('id'))
        attachment_map = {a['object_id']: a['count'] for a in attachment_counts}

        # Determine max step order reached by any part
        max_order_reached = -1
        for part in parts:
            if part.part_status in status_meaning.PROGRESS_DONE:   # through the route (6)
                # Past the LAST step's order (orders aren't 1..N, and at len(steps) the
                # last step read Pending on a finished traveler).
                max_order_reached = max(max_order_reached,
                                        max((o for _, o in ordered_steps), default=0) + 1)
            elif part.step_id and part.part_status not in status_meaning.ENDED:
                for step, order in ordered_steps:
                    if step.id == part.step_id:
                        max_order_reached = max(max_order_reached, order)
                        break

        # Build step history
        step_history = []
        for step, order in ordered_steps:
            step_id = step.id
            parts_at = parts_by_step.get(step_id, 0)
            exec_data = execution_map.get(step_id, {})
            qr_data = qr_map.get(step_id, {})

            # Determine status
            if parts_at > 0:
                step_status = 'IN_PROGRESS'
            elif order < max_order_reached:
                step_status = 'COMPLETED'
            else:
                step_status = 'PENDING'

            # Determine quality status
            quality_status = None
            if qr_data:
                if qr_data.get('failed', 0) > 0:
                    quality_status = 'FAIL'
                elif qr_data.get('repair', 0) > 0:
                    quality_status = 'REPAIR'
                elif qr_data.get('passed', 0) > 0:
                    quality_status = 'PASS'

            # Calculate duration
            started_at = exec_data.get('first_entered')
            completed_at = exec_data.get('last_exited')
            duration_seconds = None
            if started_at and completed_at:
                duration_seconds = int((completed_at - started_at).total_seconds())

            step_history.append({
                'step_id': step_id,
                'step_name': step.name,
                'step_order': order,
                'status': step_status,
                'started_at': started_at,
                'completed_at': completed_at,
                'duration_seconds': duration_seconds,
                'operator_name': operator_by_step.get(step_id),
                'quality_status': quality_status,
                'parts_at_step': parts_at,
                'parts_completed': completed_by_step.get('__completed__', 0) if step_status == 'COMPLETED' else 0,
                # Parts that have passed through this step (currently here,
                # further along, or finished the WO). This is the honest
                # denominator for "how many owe a capture on this step" —
                # unlike `parts_at_step + parts_completed`, which double-
                # counts when a step happens to be marked COMPLETED and
                # under-counts every other step whose parts have moved on.
                'parts_reached': reached_by_order.get(order, 0),
                'measurement_count': measurement_map.get(step_id, 0),
                'defect_count': defect_map.get(step_id, 0),
                'attachment_count': attachment_map.get(str(step_id), 0),
                # OSP steps read as "At supplier" in the traveler rather than
                # "In Progress" — the parts aren't in the building.
                'is_outside_process': bool(step.is_outside_process),
                'parts_at_supplier': at_supplier_by_step.get(step_id, 0),
            })

        return Response({
            'work_order_id': work_order.id,
            'process_name': process.name if process else None,
            'total_parts': total_parts,
            'step_history': step_history
        })

    @extend_schema(
        request=inline_serializer(
            name="WorkOrderSplitInput",
            fields={
                "reason": serializers.CharField(),
                "new_erp_id": serializers.CharField(),
                "part_ids": serializers.ListField(child=serializers.UUIDField(), required=False),
                "quantity": serializers.IntegerField(required=False),
                "target_process_id": serializers.UUIDField(required=False, allow_null=True),
                "notes": serializers.CharField(required=False, allow_blank=True),
            },
        ),
        responses={200: inline_serializer(
            name="WorkOrderSplitResponse",
            fields={
                "child_work_order_id": serializers.UUIDField(),
                "child_erp_id": serializers.CharField(),
                # Parts the split released: they were waiting only on what moved out.
                "moved_on": inline_serializer(name="SplitMovedOn", many=True, fields={
                    "part": serializers.CharField(), "to_step": serializers.CharField()}),
            },
        )},
    )
    @action(detail=True, methods=["post"], url_path="split")
    def split(self, request, pk=None):
        from Tracker.services.mes.work_order import split_work_order as svc
        parent = self.get_object()
        try:
            child = svc(
                parent_wo=parent,
                reason=request.data.get("reason"),
                actor=request.user,
                new_erp_id=request.data.get("new_erp_id"),
                part_ids=request.data.get("part_ids"),
                quantity=request.data.get("quantity"),
                target_process_id=request.data.get("target_process_id"),
                notes=request.data.get("notes", "") or "",
            )
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        # The parts left behind may have been waiting only on the ones just moved out — and
        # the ones moved, staged, may be a whole lot on the child now (round 3, 2): move
        # both orders' lots on, and say what moved.
        from Tracker.services.mes.work_order import move_staged_lots_on
        moved = move_staged_lots_on(parent, request.user) + move_staged_lots_on(child, request.user)
        return Response({
            "child_work_order_id": str(child.id),
            "child_erp_id": child.ERP_id,
            "moved_on": [{"part": serial, "to_step": step} for serial, step in moved],
        })

    @extend_schema(request=None, responses={200: dict})
    @action(detail=True, methods=["post"], url_path="undo_split")
    def undo_split(self, request, pk=None):
        from Tracker.services.mes.work_order import undo_split as svc
        child = self.get_object()
        try:
            parent = svc(child, actor=request.user)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            "parent_work_order_id": str(parent.id),
            "parent_erp_id": parent.ERP_id,
        })

    @extend_schema(
        request=inline_serializer(
            name="WorkOrderPlaceOnHoldInput",
            fields={
                "reason": serializers.CharField(),
                "notes": serializers.CharField(required=False, allow_blank=True),
                "expected_clear_at": serializers.DateTimeField(required=False, allow_null=True),
            },
        ),
        responses={200: dict},
    )
    @action(detail=True, methods=["post"], url_path="place_on_hold")
    def place_on_hold(self, request, pk=None):
        from Tracker.services.mes.work_order import place_on_hold as svc
        wo = self.get_object()
        try:
            hold = svc(
                wo,
                reason=request.data.get("reason"),
                placed_by=request.user,
                notes=request.data.get("notes", "") or "",
                expected_clear_at=request.data.get("expected_clear_at"),
            )
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"id": str(hold.id), "placed_at": hold.placed_at, "reason": hold.reason})

    @extend_schema(
        request=inline_serializer(name="WorkOrderClearHoldInput", fields={
            "notes": serializers.CharField(
                required=False, allow_blank=True,
                help_text="What resolved the hold. Required for Quality and Tooling holds."),
            "supervisor_email": serializers.CharField(
                required=False, allow_blank=True,
                help_text="Someone who may not clear holds: the supervisor authorising it."),
            "supervisor_password": serializers.CharField(required=False, allow_blank=True),
        }),
        responses={200: dict})
    @action(detail=True, methods=["post"], url_path="clear_hold")
    def clear_hold(self, request, pk=None):
        """Clear the open hold. Holders of clear_workorder_hold clear it directly;
        anyone else who may change the order clears it with a supervisor who holds it
        signing in on their screen (user ruling 2026-11-16) — both are recorded."""
        from Tracker.services.mes.work_order import clear_hold as svc
        wo = self.get_object()
        authorizer = None
        if not request.user.has_tenant_perm('clear_workorder_hold'):
            authorizer, err = self.verify_second_person(
                request,
                permission='clear_workorder_hold',
                throttle_prefix='hold_clear_fail',
                code_prefix='hold_clear',
                email_field='supervisor_email',
                password_field='supervisor_password',
                messages={
                    'auth_failed': 'Supervisor sign-in failed — check the email and password.',
                    'self': 'The supervisor must be someone other than you.',
                    'not_permitted': "That person can't clear holds — a shift lead, production "
                                     "manager or QA must authorise it.",
                })
            if err is not None:
                return self.second_person_error_response(err)
            if authorizer is None:
                return Response({'detail': "Clearing a hold needs a shift lead, production manager "
                                           "or QA — one of them signs in to authorise it.",
                                 'code': 'hold_clear_needs_supervisor'},
                                status=status.HTTP_403_FORBIDDEN)
        try:
            hold = svc(wo, cleared_by=request.user, notes=request.data.get("notes", "") or "",
                       authorized_by=authorizer)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        if hold is None:
            return Response({"detail": "No open hold"}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"id": str(hold.id), "cleared_at": hold.cleared_at})

    @extend_schema(request=None, responses={200: dict})
    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel(self, request, pk=None):
        """Cancel this work order — it drops out of scheduling. Refused if any part has
        already shipped/completed (can't undo delivered work)."""
        from Tracker.services.mes.work_order import cancel_work_order
        wo = self.get_object()
        try:
            cancel_work_order(wo, user=request.user)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        # Units already in work stay on the cancelled order: named, so they aren't
        # silently stranded (unstarted ones were cancelled with it).
        return Response({"id": str(wo.id), "status": wo.workorder_status,
                         "units_in_work": wo.units_in_work})

    @extend_schema(responses={200: inline_serializer(name="ShortCloseTargets", fields={
        "targets": inline_serializer(name="ShortCloseTarget", many=True, fields={
            "id": serializers.UUIDField(),
            "ERP_id": serializers.CharField(),
            "quantity": serializers.IntegerField(),
            "order_line": serializers.UUIDField(allow_null=True),
            "customer_name": serializers.CharField(allow_null=True),
        }),
        "allowed": serializers.DictField(child=serializers.ListField(child=serializers.UUIDField())),
    })})
    @action(detail=True, methods=["get"], url_path="short_close_targets", pagination_class=None,
            filter_backends=[])
    def short_close_targets(self, request, pk=None):
        """Where each unfinished unit may move at a short-close: open work orders on the
        same process, for the same customer or on no order; a customer's own unit only to
        that customer's work. `allowed` maps part id -> target ids."""
        from Tracker.services.mes.work_order import short_close_targets
        return Response(short_close_targets(self.get_object()))

    @extend_schema(
        request=inline_serializer(name="ReopenWorkOrderRequest", fields={"reason": serializers.CharField()}),
        responses={200: OpenApiTypes.OBJECT},
        description="Reopen a work order short-closed by mistake, with a reason. Scrapped "
                    "units stay scrapped and moved units stay moved.")
    @action(detail=True, methods=["post"], url_path="reopen")
    def reopen(self, request, pk=None):
        from Tracker.services.mes.work_order import reopen_short_closed
        try:
            wo = reopen_short_closed(self.get_object(), user=request.user,
                                     reason=request.data.get('reason', ''))
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'id': str(wo.id), 'workorder_status': wo.workorder_status})

    @extend_schema(
        request=inline_serializer(name="ShortCloseWorkOrderRequest", fields={
            "reason": serializers.CharField(),
            "dispositions": inline_serializer(name="ShortCloseDisposition", many=True, fields={
                "part": serializers.UUIDField(),
                "action": serializers.ChoiceField(choices=['SCRAP', 'MOVE']),
                "target_work_order": serializers.UUIDField(required=False, allow_null=True),
                # A core scrapped here says why, as its own Scrap does.
                **core_scrap_fields(),
            }),
            "return_shortfall": serializers.BooleanField(required=False, allow_null=True),
            "raise_targets": inline_serializer(name="ShortCloseRaiseTarget", many=True, required=False, fields={
                "work_order": serializers.UUIDField(),
                "raise_quantity": serializers.BooleanField(),
            }),
        }),
        responses={200: OpenApiTypes.OBJECT})
    @action(detail=True, methods=["post"], url_path="short_close")
    def short_close(self, request, pk=None):
        """Complete this work order with fewer built than planned. Each unfinished unit
        is scrapped or moved to another open work order on the same process; the order
        reads Completed, short-closed, with the reason. Same permission as Cancel."""
        from Tracker.services.mes.work_order import short_close_work_order
        wo = self.get_object()
        rows = request.data.get("dispositions") or []
        dispositions = {str(r.get("part")): {**r, **core_scrap_input(r)}
                        for r in rows if isinstance(r, dict)}
        try:
            short_close_work_order(
                wo, reason=request.data.get("reason", ""), user=request.user,
                dispositions=dispositions,
                return_shortfall=request.data.get("return_shortfall"),
                raise_targets={str(r.get("work_order")): r.get("raise_quantity")
                               for r in (request.data.get("raise_targets") or []) if isinstance(r, dict)})
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"id": str(wo.id), "status": wo.workorder_status, "short_closed": True})

    # --- Release gate --------------------------------------------------------

    @extend_schema(responses={200: inline_serializer(
        name="WorkOrderReleaseReadiness",
        fields={
            "work_order_id": serializers.CharField(),
            "erp_id": serializers.CharField(),
            "ok": serializers.BooleanField(),
            "blockers": inline_serializer(name="ReleaseBlocker", many=True, fields={
                "code": serializers.CharField(), "detail": serializers.CharField()}),
            "warnings": inline_serializer(name="ReleaseWarning", many=True, fields={
                "code": serializers.CharField(), "detail": serializers.CharField()}),
        })})
    @action(detail=True, methods=["get"], url_path="release_readiness")
    def release_readiness(self, request, pk=None):
        """Would this work order release clean? `blockers` are conditions that would
        make the released plan fiction (no routing/timings, unstaffable step);
        `warnings` (material) inform but don't require an override."""
        from Tracker.services.mes.release import evaluate_release
        return Response(evaluate_release(self.get_object()).as_dict())

    @extend_schema(
        request=inline_serializer(name="ReleaseWorkOrderRequest", fields={
            "override_reason": serializers.CharField(required=False, allow_blank=True)}),
        responses={200: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT})
    @action(detail=True, methods=["post"], url_path="release")
    def release(self, request, pk=None):
        """Authorize this work order for scheduling. Returns 409 with the blockers when
        it isn't ready and no `override_reason` was supplied — the gate is advisory, so
        re-POST with a reason to release anyway (the reason is recorded)."""
        from Tracker.services.mes.release import ReleaseBlocked, release_work_order
        wo = self.get_object()
        try:
            readiness = release_work_order(
                wo, request.user, request.data.get("override_reason", "") or "")
        except ReleaseBlocked as exc:
            return Response({"detail": str(exc), "blockers": exc.blockers},
                            status=status.HTTP_409_CONFLICT)
        return Response({
            "id": str(wo.id), "released_at": wo.released_at,
            "overridden": bool(wo.release_override_reason),
            "warnings": list(readiness.warnings),
        })

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    @action(detail=True, methods=["post"], url_path="unrelease")
    def unrelease(self, request, pk=None):
        """Withdraw authorization — the solver stops planning it under manual mode."""
        from Tracker.services.mes.release import unrelease_work_order
        wo = unrelease_work_order(self.get_object(), request.user)
        return Response({"id": str(wo.id), "released_at": wo.released_at})

    @extend_schema(responses={200: inline_serializer(
        name="ReleaseQueue",
        fields={
            "release_mode": serializers.CharField(),
            "count": serializers.IntegerField(),
            "work_orders": inline_serializer(
                name="ReleaseQueueRow", many=True, fields={
                    "id": serializers.CharField(),
                    "erp_id": serializers.CharField(),
                    "part_type": serializers.CharField(allow_null=True),
                    "process": serializers.CharField(allow_null=True),
                    "status": serializers.CharField(),
                    "priority": serializers.IntegerField(),
                    "quantity": serializers.IntegerField(),
                    "open_units": serializers.IntegerField(),
                    "due_date": serializers.DateField(allow_null=True),
                    "ready": serializers.BooleanField(),
                    "blockers": inline_serializer(
                        name="QueueBlocker", many=True, fields={
                            "code": serializers.CharField(),
                            "detail": serializers.CharField()}),
                    "warnings": inline_serializer(
                        name="QueueWarning", many=True, fields={
                            "code": serializers.CharField(),
                            "detail": serializers.CharField()}),
                }),
        })})
    @action(detail=False, methods=["get"], url_path="release_queue")
    def release_queue(self, request):
        """Open work orders awaiting release, each with its readiness — the planner's
        "what can I pull in?" inbox. Readiness is evaluated against ONE shared context,
        so a 40-order queue costs the same handful of queries as a single order."""
        from Tracker.models.scheduling import ReleaseMode
        from Tracker.services.mes.release import (
            build_release_context, evaluate_release, releasable_work_orders,
        )
        from Tracker.services.scheduling import data as sched_data

        ctx = build_release_context(self.tenant)
        rows = []
        # From the viewset's own scoped rows (for_user): it never returns what a list wouldn't.
        for wo in releasable_work_orders(self.tenant).filter(id__in=self.get_queryset().values("id")):
            r = evaluate_release(wo, ctx)
            # A reman core is a part, so it is counted with the parts.
            open_units = sum(1 for p in wo.parts.all()
                             if p.part_status not in sched_data._UNSCHEDULABLE_PART_STATUSES)
            rows.append({
                "id": str(wo.id), "erp_id": wo.ERP_id,
                "part_type": (wo.process.part_type.name
                              if wo.process and wo.process.part_type else None),
                "process": wo.process.name if wo.process else None,
                "status": wo.workorder_status,
                "priority": wo.priority, "quantity": wo.quantity,
                "open_units": open_units,
                "due_date": wo.expected_completion,
                "ready": r.ok,
                "blockers": list(r.blockers), "warnings": list(r.warnings),
            })
        # The workload-control recommendation ships WITH the queue rather than from
        # its own endpoint: the dialog always needs both, they compute from the same
        # reference data (loading it twice would double the cost), and one round trip
        # beats two. Advisory — returning it releases nothing.
        from Tracker.services.planning.workload_control import recommend_release
        return Response({
            "release_mode": sched_data._release_mode(self.tenant) or ReleaseMode.AUTO,
            "count": len(rows),
            "work_orders": rows,
            "recommendation": recommend_release(self.tenant),
        })

    @extend_schema(
        request=inline_serializer(name="BulkReleaseRequest", fields={
            "ids": serializers.ListField(child=serializers.UUIDField()),
            "override_reason": serializers.CharField(required=False, allow_blank=True)}),
        responses={200: OpenApiTypes.OBJECT})
    @action(detail=False, methods=["post"], url_path="bulk_release")
    def bulk_release(self, request):
        """Release many work orders at once. Per-order outcome, never all-or-nothing:
        releasing 12 where 2 aren't ready releases the 10 and reports the 2."""
        from Tracker.services.mes.release import bulk_release as svc
        ids = request.data.get("ids") or []
        if not isinstance(ids, list):
            return Response({"detail": "`ids` must be a list."},
                            status=status.HTTP_400_BAD_REQUEST)
        results = svc(self.tenant, ids, request.user,
                      request.data.get("override_reason", "") or "")
        return Response({
            "results": results,
            "released": sum(1 for r in results if r["ok"]),
            "blocked": sum(1 for r in results if not r["ok"]),
        })

    @extend_schema(responses={200: inline_serializer(
        name="WorkOrderMakeupStatus",
        fields={
            "target_good": serializers.IntegerField(),
            "alive": serializers.IntegerField(),
            "good": serializers.IntegerField(),
            "scrapped": serializers.IntegerField(),
            "shortfall": serializers.IntegerField(),
        })})
    @action(detail=True, methods=["get"], url_path="makeup_status")
    def makeup_status(self, request, pk=None):
        """Make-up gap for this WO: good parts owed (`target_good`) vs. still alive;
        `shortfall` is how many replacements a make-up would create to cover scrap that
        outran the expected yield."""
        from Tracker.services.mes.makeup import work_order_shortfall
        return Response(work_order_shortfall(self.get_object()))

    # request=None: the action takes no body — it acts on the WorkOrder named
    # in the path. Undeclared, spectacular assumed the model serializer, so the
    # generated client's type demanded a full WorkOrder body and the caller had
    # to pass `undefined as never`.
    @extend_schema(request=None, responses={200: inline_serializer(
        name="WorkOrderCreateMakeupResponse",
        fields={
            "created": serializers.IntegerField(),
            "target_good": serializers.IntegerField(),
            "alive": serializers.IntegerField(),
            "good": serializers.IntegerField(),
            "scrapped": serializers.IntegerField(),
            "shortfall": serializers.IntegerField(),
        })})
    @action(detail=True, methods=["post"], url_path="create_makeup")
    def create_makeup(self, request, pk=None):
        """Planner-confirmed make-up: spawn replacement parts (flagged `is_makeup`) at the
        route's first step to cover the shortfall, and flag the schedule for re-solve."""
        from Tracker.services.mes.makeup import create_makeup_parts
        return Response(create_makeup_parts(self.get_object(), user=request.user))

    @extend_schema(responses={200: inline_serializer(
        name="WorkOrderMaterialRequirements",
        fields={"rows": serializers.ListField(child=inline_serializer(
            name="WorkOrderMaterialRequirementRow",
            fields={
                "component": serializers.CharField(),
                "kind": serializers.CharField(),           # BUY / MAKE
                # On a BUY row: MATERIAL (raw material) vs PART_TYPE (a bought part).
                # Null on MAKE rows — nothing is being purchased.
                "buy_kind": serializers.CharField(allow_null=True),
                "safety_stock": serializers.FloatField(),
                "source": serializers.CharField(),
                # Required: line qty × WO qty for a new build; for a reman order, read
                # per core from its stage and rebuild plan (services/reman/demand.py).
                "quantity": serializers.FloatField(),
                # Expected replacements on units not yet opened. Never in short_qty.
                "forecast": serializers.FloatField(),
                "unit_of_measure": serializers.CharField(),
                "consumed_at_step": serializers.CharField(allow_null=True),
                "on_hand": serializers.FloatField(),
                "incoming": serializers.FloatField(),       # promised receipts (BUY) / live child WOs (MAKE)
                # What the core bank could yield once torn down. Its own number, NOT
                # netted into short_qty: teardown has not happened, so this is a
                # forecast sitting beside facts, and netting it would let a planner
                # skip an order on stock that does not exist yet.
                "recoverable": serializers.FloatField(),
                "short_qty": serializers.FloatField(),
                "status": serializers.CharField(),          # ok / short / building
                "is_optional": serializers.BooleanField(),
                # An optional line's expected use (quantity x usage %, net of draws);
                # null without a usage %.
                "expected": serializers.FloatField(allow_null=True),
                # "When to order" — set on short BUY lines; null for MAKE / covered lines.
                "lead_time_days": serializers.IntegerField(allow_null=True),
                "need_by": serializers.DateField(allow_null=True),
                "order_by": serializers.DateField(allow_null=True),
            })),
        # The order is held: its material still counts, the hold shown (ruling 12/17).
        "held": serializers.BooleanField(),
        "hold_reason": serializers.CharField(allow_null=True),
        "hold_kind": serializers.CharField(allow_null=True)})})
    @action(detail=True, methods=["get"], url_path="material_requirements")
    def material_requirements(self, request, pk=None):
        """The 'what this job needs' readout — top-level BOM components × WO quantity,
        bucketed by consumed-at-step, with a shortage flag vs on-hand + promised. Picklist-
        *lite*: no bins / lot picking / reservations (that's the ERP/WMS's job)."""
        from Tracker.services.mes.requirements import work_order_material_requirements
        return Response(work_order_material_requirements(self.get_object()))

    @extend_schema(responses={200: inline_serializer(
        name="WorkOrderLabor",
        fields={
            "rows": inline_serializer(name="WorkOrderLaborRow", many=True, fields={
                "user_id": serializers.IntegerField(),
                "name": serializers.CharField(),
                "direct_hours": serializers.FloatField(),
                "rework_hours": serializers.FloatField(),
            }),
            "direct_hours": serializers.FloatField(),
            "rework_hours": serializers.FloatField(),
            # Null when no step on the route carries a time standard.
            "planned_hours": serializers.FloatField(allow_null=True),
        })})
    @action(detail=True, methods=["get"], url_path="labor")
    def labor(self, request, pk=None):
        """Actual direct and rework hours on this job to date, per operator, derived from
        the step records, beside the route's planned operator hours where its steps have
        time standards (services/mes/labor_report.work_order_labor)."""
        from Tracker.services.mes.labor_report import work_order_labor
        return Response(work_order_labor(self.get_object()))

    @extend_schema(
        request=inline_serializer(
            name="WorkOrderBulkPlaceOnHoldInput",
            fields={
                "ids": serializers.ListField(child=serializers.UUIDField()),
                "reason": serializers.CharField(),
                "notes": serializers.CharField(required=False, allow_blank=True),
                "expected_clear_at": serializers.DateTimeField(required=False, allow_null=True),
            },
        ),
        responses={200: inline_serializer(
            name="WorkOrderBulkPlaceOnHoldResponse",
            fields={"results": serializers.ListField(child=serializers.DictField())},
        )},
    )
    @action(detail=False, methods=["post"], url_path="bulk_place_on_hold")
    def bulk_place_on_hold(self, request):
        from Tracker.services.mes.work_order import bulk_place_on_hold as svc
        ids = request.data.get("ids") or []
        reason = request.data.get("reason")
        if not isinstance(ids, list) or not reason:
            return Response({"detail": "ids (list) and reason are required"},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            results = svc(
                tenant_id=self.tenant.id if self.tenant else None,
                work_order_ids=ids,
                reason=reason,
                placed_by=request.user,
                notes=request.data.get("notes", "") or "",
                expected_clear_at=request.data.get("expected_clear_at"),
            )
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"results": [r.to_dict() for r in results]})

    @extend_schema(
        responses={200: inline_serializer(
            name="WorkOrderStepMetricsResponse",
            fields={
                "steps": serializers.ListField(child=serializers.DictField()),
            },
        )},
    )
    @action(detail=True, methods=["get"], url_path="step_metrics")
    def step_metrics(self, request, pk=None):
        """4c — live part distribution per step for the flow-map overlay.

        Returns, for each step that currently holds live (non-terminal) parts on
        this work order, the total count plus an attention breakdown
        (in-rework / quarantined / awaiting-QA / on-hold). A single grouped
        query — accurate regardless of list pagination, unlike counting a capped
        client-side page."""
        from django.db.models import Count
        from Tracker.models import Parts

        wo = self.get_object()
        from Tracker.services.mes.parts import TERMINAL_PART_STATUSES

        # for_user (not raw .objects): the overlay must count only parts this
        # user can see — same row-level scoping (relationship / classification /
        # export-control) as the parts list — so the map can't leak counts of
        # restricted parts. `Parts` is unused now; qs_for_user supplies the base.
        rows = (
            self.qs_for_user(Parts)
            .filter(work_order=wo)
            .exclude(part_status__in=TERMINAL_PART_STATUSES)
            .exclude(step__isnull=True)
            .values("step_id", "part_status")
            .annotate(n=Count("id"))
        )

        # Roll up per step.
        by_step: dict[str, dict] = {}
        for r in rows:
            sid = str(r["step_id"])
            entry = by_step.setdefault(sid, {
                "step_id": sid, "total": 0,
                "in_rework": 0, "quarantined": 0, "awaiting_qa": 0,
            })
            n = r["n"]
            status_val = r["part_status"]
            entry["total"] += n
            if status_val in status_meaning.IN_REWORK:
                entry["in_rework"] += n
            elif status_val == "QUARANTINED":
                entry["quarantined"] += n
            elif status_val == "AWAITING_QA":
                entry["awaiting_qa"] += n

        return Response({"steps": list(by_step.values())})

    @extend_schema(
        request=inline_serializer(
            name="WorkOrderBulkClearHoldInput",
            fields={"ids": serializers.ListField(child=serializers.UUIDField()),
                    "notes": serializers.CharField(
                        required=False, allow_blank=True,
                        help_text="Resolution note for every hold cleared. Quality and "
                                  "Tooling holds without one are refused per row.")},
        ),
        responses={200: inline_serializer(
            name="WorkOrderBulkClearHoldResponse",
            fields={"results": serializers.ListField(child=serializers.DictField())},
        )},
    )
    @action(detail=False, methods=["post"], url_path="bulk_clear_hold")
    def bulk_clear_hold(self, request):
        from Tracker.services.mes.work_order import bulk_clear_hold as svc
        ids = request.data.get("ids") or []
        if not isinstance(ids, list):
            return Response({"detail": "ids must be a list"}, status=status.HTTP_400_BAD_REQUEST)
        results = svc(
            tenant_id=self.tenant.id if self.tenant else None,
            work_order_ids=ids,
            cleared_by=request.user,
            notes=request.data.get("notes", "") or "",
        )
        return Response({"results": [r.to_dict() for r in results]})

    @extend_schema(
        request=inline_serializer(name="WorkOrderBulkAddPartsInput", fields={
            "part_type": TenantScopedPrimaryKeyRelatedField(queryset=PartTypes.unscoped.all()),
            "step": TenantScopedPrimaryKeyRelatedField(queryset=Steps.unscoped.all()),
            "quantity": serializers.IntegerField(min_value=1),
            "erp_id_start": serializers.IntegerField(required=False, allow_null=True, min_value=1),
        }),
        responses={201: inline_serializer(name="WorkOrderBulkAddPartsResponse", fields={
            "count": serializers.IntegerField(),
            "created_part_ids": serializers.ListField(child=serializers.UUIDField()),
        })},
        description="Create N Parts attached to this WO via services.mes.work_order.bulk_add_parts_to_workorder.",
    )
    @action(detail=True, methods=["post"], url_path="bulk_add_parts")
    def bulk_add_parts(self, request, pk=None):
        """Create N Parts on this WO. Atomic.

        Body: { part_type, step, quantity, erp_id_start? } — new units start PENDING; a status
        is set by events and the dedicated actions, never at creation (2026-11-30).
        Returns: { count, created_part_ids }
        """
        from Tracker.services.mes.work_order import bulk_add_parts_to_workorder

        wo = self.get_object()

        part_type_id = request.data.get('part_type')
        step_id = request.data.get('step')
        quantity = request.data.get('quantity')
        erp_id_start = request.data.get('erp_id_start')   # default: after every serial made

        if not all([part_type_id, step_id, quantity]):
            return Response(
                {"detail": "Missing required fields: part_type, step, quantity"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            quantity_int = int(quantity)
            erp_id_start_int = int(erp_id_start) if erp_id_start not in (None, "") else None
        except (TypeError, ValueError):
            return Response({"detail": "quantity and erp_id_start must be integers"},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            part_type = PartTypes.objects.get(id=part_type_id)
            step = Steps.objects.get(id=step_id)
        except (PartTypes.DoesNotExist, Steps.DoesNotExist) as e:
            return Response({"detail": f"Invalid reference: {e}"},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            new_parts = bulk_add_parts_to_workorder(
                wo,
                part_type=part_type,
                step=step,
                quantity=quantity_int,
                erp_id_start=erp_id_start_int,
                count_as_started=True,
            )
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                "count": len(new_parts),
                "created_part_ids": [str(p.id) for p in new_parts],
            },
            status=status.HTTP_201_CREATED,
        )

    def perform_destroy(self, instance):
        # Delete archives (SecureModel): its live units stayed workable while the line
        # offered them again. Refused while it has any (work_order.delete_refusal).
        from Tracker.services.mes.work_order import delete_refusal
        refusal = delete_refusal(instance)
        if refusal:
            raise serializers.ValidationError(refusal)
        super().perform_destroy(instance)
        # Its order no longer has the job (job_changed_order: rechecked, plan out of date).
        from Tracker.services.mes.work_order import job_changed_order
        instance.archived = True   # delete archives it
        job_changed_order(instance, instance.related_order_id)

    @extend_schema(
        request=inline_serializer(
            name="WorkOrderSetQuantityInput",
            fields={"quantity": serializers.IntegerField(min_value=0)},
        ),
        responses={200: inline_serializer(
            name="WorkOrderSetQuantityResponse",
            fields={"quantity": serializers.IntegerField(),
                    "added": serializers.IntegerField(),
                    "cancelled": serializers.IntegerField(),
                    "units_in_work": serializers.ListField(child=serializers.CharField(), required=False)},
        )},
        description="Set a WO's quantity: add parts (increase) or cancel unstarted parts (decrease).",
    )
    @action(detail=True, methods=["post"], url_path="set_quantity")
    def set_quantity(self, request, pk=None):
        """Change this WO's quantity from the Gantt. Increase → spawns parts at the
        process's first step; decrease → cancels excess UNSTARTED (un-worked) parts.
        400 if a decrease can't be met from unstarted parts."""
        from Tracker.services.mes.work_order import (
            increase_work_order_quantity, reduce_work_order_quantity,
        )
        wo = self.get_object()
        try:
            new_q = int(request.data.get('quantity'))
        except (TypeError, ValueError):
            return Response({"detail": "quantity must be an integer"},
                            status=status.HTTP_400_BAD_REQUEST)
        if new_q < 0:
            return Response({"detail": "quantity must be >= 0"}, status=status.HTTP_400_BAD_REQUEST)
        if new_q == 0:
            # No units started is a cancel (user ruling 12/30): the cancel's own permission
            # and service, not a quantity change.
            if not request.user.has_tenant_perm('cancel_workorder'):
                return Response({"detail": "Taking a work order to 0 cancels it, and you can't "
                                 "cancel work orders."}, status=status.HTTP_403_FORBIDDEN)
            from Tracker.services.mes.work_order import cancel_work_order
            open_units = Parts.objects.live().filter(work_order=wo).exclude(
                part_status__in=status_meaning.ENDED).count()
            try:
                cancel_work_order(wo, user=request.user)
            except ValueError as e:
                return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
            # What the cancel did: the unstarted units it cancelled, and the ones already
            # in work it left on the floor, named — as the Cancel action tells it.
            in_work = list(getattr(wo, 'units_in_work', None) or [])
            return Response({"quantity": 0, "added": 0, "cancelled": max(0, open_units - len(in_work)),
                             "units_in_work": in_work})
        # Parts started — the quantity, scrapped units included (ruling 10/29), as the
        # dialog shows it; against live units, lowering could add a unit.
        from Tracker.services.mes.work_order import pin_order_quantity
        current = wo.quantity or 0
        added = cancelled = 0
        try:
            if new_q > current:
                added = increase_work_order_quantity(wo, new_q, user=request.user)
            elif new_q < current:
                pin_order_quantity(wo)
                cancelled = reduce_work_order_quantity(wo, new_q, user=request.user)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"quantity": new_q, "added": added, "cancelled": cancelled})


# ===== STEPS & PROCESS VIEWSETS =====

class StepFilterSet(django_filters.FilterSet):
    """Steps list filters. `standalone` (no process membership) + `step_type` let the
    standard list endpoint serve Receiving Inspection Plans — standalone RECEIVING
    steps — with DRF's built-in pagination, no custom action needed."""
    standalone = django_filters.BooleanFilter(
        field_name="process_memberships", lookup_expr="isnull",
        help_text="True = steps not attached to any process (e.g. purchased-material RIPs).")

    class Meta:
        model = Steps
        # Steps link to processes via the ProcessStep junction table.
        fields = {
            "process_memberships__process": ["exact"],
            "process_memberships__process__part_type": ["exact"],
            "part_type": ["exact"],
            "step_type": ["exact"],
            # Station mapping: steps at a work-center, or unmapped (isnull=true —
            # the "no station" bucket the mapping UI surfaces).
            "work_center": ["exact", "isnull"],
            # The list spans versions; editors and counts want the live rows.
            "is_current_version": ["exact"],
        }


@extend_schema(parameters=[
    OpenApiParameter(name="process", type=str, location=OpenApiParameter.QUERY, required=False,
                     description="Filter steps by process UUID (via ProcessStep)"),
    OpenApiParameter(name="part_type", type=str, location=OpenApiParameter.QUERY, required=False,
                     description="Filter steps by process's part type UUID"), ])
@extend_schema_view(
    partial_update=extend_schema(
        parameters=[
            OpenApiParameter(
                name='process',
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Process version the edit is scoped to. When supplied, "
                    "the resulting new Step version is junctioned into "
                    "that process's ProcessStep row only - the original "
                    "Step row stays attached to every other process "
                    "version that references it. Used by the PCR-DRAFT "
                    "editing flow to keep concurrent PCRs isolated."
                ),
            ),
        ],
    ),
    update=extend_schema(
        parameters=[
            OpenApiParameter(
                name='process',
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=False,
                description="See partial_update.",
            ),
        ],
    ),
)
class StepsViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    queryset = Steps.unscoped.all()
    serializer_class = StepsSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = StepFilterSet
    search_fields = ["part_type__name", "material__name", "name"]
    ordering_fields = ["part_type__name", "material__name", "name"]
    ordering = ["name"]
    # Sampling is a quality decision (presets SAMPLING_RULE_WRITE, 2026-10-06): the
    # sampling perms gate it, not add_steps (POST's default) — which let Engineering /
    # Production Manager / Document Controller author sampling and kept QA Inspector out.
    action_permissions = {'update_sampling_rules': ['add_samplingruleset', 'change_samplingruleset']}
    crud_exempt_actions = {'update_sampling_rules'}

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Steps.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        # requirements: every gate flag the serializer reads (block_on_quarantine,
        # requires_qa_signoff, …) walks step.requirements.all() — one query per flag
        # per step without it. timing and required_tooling: one query each per step.
        return qs.select_related(
            'part_type', 'material', 'work_center'
        ).prefetch_related('process_memberships__process', 'requirements', 'timing',
                           'required_tooling')

    @extend_schema(request=StepSamplingRulesUpdateSerializer, responses={
        200: StepsSerializer},
                   methods=["POST"], description="Update or create a sampling rule set for this step")
    @action(detail=True, methods=["post"])
    def update_sampling_rules(self, request, pk=None):
        """
        POST /steps/:id/update_sampling_rules/
        Body:
        {
            "rules": [...],
            "fallback_rules": [...],
            "fallback_duration": 5
        }
        """
        step = self.get_object()
        from Tracker.viewsets.qms import _require_step_content_editable
        _require_step_content_editable(step)
        serializer = StepSamplingRulesUpdateSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)

        # Use serializer method that calls model method
        serializer.update_step_rules(step)

        # Refresh and return the updated step
        step.refresh_from_db()
        return Response(StepsSerializer(step, context={"request": request}).data)

    @extend_schema(
        request=inline_serializer(
            name="CreateReceivingPlanInput",
            fields={"part_type": serializers.UUIDField(required=False),
                    "material": serializers.UUIDField(required=False),
                    "name": serializers.CharField(required=False, allow_blank=True)}),
        responses={201: StepsSerializer},
        description="Create a process-free RECEIVING step (a purchased-material Receiving "
                    "Inspection Plan) for a bought part type or a raw material — give one of "
                    "`part_type` / `material`. Never adopts an in-process RECEIVING step.")
    @action(detail=False, methods=["post"], url_path="create_receiving_plan")
    def create_receiving_plan(self, request):
        from Tracker.models import Material
        from Tracker.services.qms import receiving_inspection
        pt_id, mat_id = request.data.get("part_type"), request.data.get("material")
        if bool(pt_id) == bool(mat_id):
            return Response({"detail": "Give the part type or the material the plan inspects — one of the two."},
                            status=status.HTTP_400_BAD_REQUEST)
        # tenant-safe: .objects auto-scopes to the request tenant
        item = (PartTypes.objects.filter(pk=pt_id).first() if pt_id
                else Material.objects.filter(pk=mat_id).first())
        if item is None:
            return Response({"detail": "Part type or material not found."}, status=status.HTTP_404_NOT_FOUND)
        step = receiving_inspection.create_standalone_receiving_plan(
            item, name=request.data.get("name", ""), user=request.user)
        return Response(StepsSerializer(step, context={"request": request}).data,
                        status=status.HTTP_201_CREATED)

    @extend_schema(
        responses=inline_serializer(name='StepMachines', fields={
            'machines': inline_serializer(name='StepMachine', many=True, fields={
                'id': serializers.UUIDField(),
                'name': serializers.CharField(),
                'status': serializers.CharField(),
                'refusal': serializers.CharField(allow_null=True),
            }),
        }),
        description="The production machines a step runs on (authored affinities, best "
                    "first; tooling left out), each with why it can't run work now, if it "
                    "can't — the Start Work machine picker.",
    )
    @action(detail=True, methods=["get"])
    def machines(self, request, pk=None):
        from Tracker.services.mes.gates import machine_refusal
        from Tracker.services.mes.parts import production_machines
        step = self.get_object()
        return Response({'machines': [
            {'id': str(m.id), 'name': m.name, 'status': m.status,
             'refusal': machine_refusal(m)}
            for m in production_machines(step.id)]})

    @extend_schema(responses=StepWithResolvedRulesSerializer)
    @action(detail=True, methods=["get"])
    def resolved_rules(self, request, pk=None):
        """
        GET /steps/:id/resolved_rules/
        Returns the active + fallback rulesets for a given step
        """
        step = self.get_object()
        # Returns active_ruleset and fallback_ruleset at top level (no version field).
        serializer = StepWithResolvedRulesSerializer(step, context={'request': request})
        return Response(serializer.data)

    @extend_schema(
        request=inline_serializer(
            name='CreateStepRevisionInput',
            fields={'change_description': serializers.CharField()},
        ),
        responses={201: StepsSerializer},
        description=(
            "Create a new revision of a Step. "
            "All child rows (StepMeasurementRequirement, StepRequirement, and "
            "step-owned TrainingRequirement) are copied to the new version. "
            "Returns the new version with incremented version number."
        ),
    )
    @action(detail=True, methods=['post'], url_path='revisions')
    def create_revision(self, request, pk=None):
        """Create a new version of this step.

        PATCH routes content edits through create_new_version via the
        serializer's update() method. This endpoint is the explicit
        "create a new revision" path when callers want full control.
        Returns 201 with the new version.
        """
        from Tracker.services.mes.steps import create_new_step_version

        step = self.get_object()
        change_description = request.data.get('change_description', '')

        try:
            new_version = create_new_step_version(
                step,
                user=request.user,
                change_description=change_description,
            )
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            StepsSerializer(new_version, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


# ===== STEP EXECUTION VIEWSET =====

class GateDecisionViewSet(TenantScopedMixin, viewsets.ReadOnlyModelViewSet):
    """The gate decision log, read-only: how each gate was cleared for each visit —
    passed, overridden by a supervisor, bypassed by an approved request (written by
    services/mes/gates.py). Filter by visit, part, gate, stage or outcome."""
    from Tracker.models import GateDecision
    queryset = GateDecision.unscoped.select_related('decided_by')
    serializer_class = GateDecisionSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = {
        'step_execution': ['exact'],
        'step_execution__part': ['exact'],
        'gate': ['exact', 'in'],
        'stage': ['exact'],
        'outcome': ['exact', 'in'],
    }
    ordering_fields = ['decided_at']
    ordering = ['decided_at']


@extend_schema_view(
    # create() reads the second-person override credentials off request.data,
    # outside the serializer -- see StepExecutionCreateSerializer.
    create=extend_schema(request=StepExecutionCreateSerializer),
)
class StepExecutionViewSet(TenantScopedMixin, ListMetadataMixin, StartGateMixin,
                           viewsets.ModelViewSet):
    """
    ViewSet for step execution tracking (workflow engine).

    Provides:
    - CRUD for step executions
    - WIP queries (work in progress)
    - Operator workload tracking
    - Step history for parts

    Used by the workflow engine for tracking part progression through steps.
    """
    queryset = StepExecution.unscoped.all()
    serializer_class = StepExecutionSerializer
    # Saving work in progress is gated like committing it (substep submit), not as
    # creating an execution — POST would otherwise demand add_stepexecution.
    crud_exempt_actions = {'save_draft', 'flag_override', 'reassign'}
    # Reviewing training overrides across parts is browsing the trail across records
    # (Tenant Admin, Document Controller, QA Manager, Auditor). Flagging one as given
    # wrongly is the override authority's call (leads, QA manager, production manager).
    action_permissions = {'save_draft': ['add_substepcompletion'],
                          'training_overrides': ['view_auditlog'],
                          'flag_override': ['override_training_gate'],
                          # Take over / hand off a step in progress: the leads, the
                          # production manager, the QA manager (2026-11-03).
                          'reassign': ['reassign_stepexecution'],
                          'hand_off_candidates': ['reassign_stepexecution']}
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = {
        'part': ['exact', 'isnull'],
        'step': ['exact'],
        'step__process_memberships__process': ['exact'],  # Steps are now linked via ProcessStep
        # Surface routing — see Documents/WORK_CENTER_DESIGN.md.
        'step__work_center': ['exact', 'in', 'isnull'],
        'step__work_center__kind': ['exact', 'in'],
        'status': ['exact', 'in'],
        'assigned_to': ['exact', 'isnull'],
        'visit_number': ['exact', 'gte', 'lte'],
    }
    search_fields = ['part__ERP_id', 'step__name']
    ordering_fields = ['entered_at', 'exited_at', 'visit_number', 'status']
    ordering = ['-entered_at']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return StepExecution.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs.select_related(
            'part', 'part__part_type', 'step', 'step__part_type',
            'assigned_to', 'completed_by', 'next_step'
        )

    def get_serializer_class(self):
        if self.action == 'list':
            return StepExecutionListSerializer
        return StepExecutionSerializer

    @extend_schema(
        parameters=[
            OpenApiParameter('since', OpenApiTypes.DATE, description='Overrides on or after this date'),
            OpenApiParameter('until', OpenApiTypes.DATE, description='Overrides on or before this date'),
        ],
        responses=inline_serializer('TrainingOverrideRow', many=True, fields={
            'execution_id': serializers.UUIDField(),
            'part_id': serializers.UUIDField(),
            'part_erp_id': serializers.CharField(),
            'work_order_erp_id': serializers.CharField(allow_null=True),
            'step_name': serializers.CharField(),
            'visit_number': serializers.IntegerField(),
            'worker_name': serializers.CharField(),
            'authorized_by_name': serializers.CharField(),
            'reason': serializers.CharField(),
            'at': serializers.DateTimeField(allow_null=True),
            'missing_training': serializers.ListField(child=serializers.CharField()),
            'flagged': serializers.BooleanField(),
            'flag_reason': serializers.CharField(),
            'flagged_by_name': serializers.CharField(),
            'flagged_at': serializers.DateTimeField(allow_null=True),
        }),
    )
    @action(detail=False, methods=['get'], url_path='training-overrides', pagination_class=None)
    def training_overrides(self, request):
        """Every step a supervisor let someone work without the required training, across
        parts, newest first: who authorised it, for whom, on which step and part, why."""
        from Tracker.services.mes.lifecycle import training_override_rows
        try:
            rows = training_override_rows(
                self.get_queryset(),
                since=request.query_params.get('since'), until=request.query_params.get('until'))
        except ValueError:
            return Response({'detail': 'since and until are dates (YYYY-MM-DD).'},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(rows)

    @extend_schema(
        request=inline_serializer('FlagOverrideInput', fields={'reason': serializers.CharField()}),
        responses={200: inline_serializer('FlagOverrideResponse', fields={
            'execution_id': serializers.UUIDField(), 'flagged': serializers.BooleanField()})},
        description="Flag a training override given wrongly, for QA review. The override "
                    "stays (the work happened under it); the flag and its reason show in the "
                    "overrides review.")
    @action(detail=True, methods=['post'], url_path='flag-override')
    def flag_override(self, request, pk=None):
        from Tracker.services.mes.lifecycle import flag_override
        try:
            ex = flag_override(self.get_object(), request.user, request.data.get('reason', ''))
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'execution_id': str(ex.id), 'flagged': True})

    # The training / revisit / reassignment supervisor escape on every start path:
    # `StartGateMixin` (viewsets/mixins/start_gate.py).

    def create(self, request, *args, **kwargs):
        # Gate the transition INTO active work. `useEnsureStepExecution` (the
        # operator's Start-Work funnel) POSTs a row with status=IN_PROGRESS —
        # that's the real authorization point. A part merely arriving at a step
        # (PENDING) isn't gated; nobody is working it yet. The workflow engine
        # creates executions via the ORM, not this HTTP path, so it is untouched.
        from Tracker.services.mes.gates import StartContext, assert_machine_eligible, decide_start
        self._pending_start = None
        self._chosen = None
        # One open visit per part and step: a create for a part that already has one
        # there (a retry, a scan, a race with the list-then-claim) starts THAT visit,
        # through the same start decision as claim — it made a second open visit
        # (gate walk 2026-11-12). Anything else is refused.
        open_visit = self._open_visit(request)
        if open_visit is not None:
            if str(request.data.get('status', '')).upper() != 'IN_PROGRESS':
                return Response({'detail': "This part already has an open visit at this step.",
                                 'execution': str(open_visit.id)},
                                status=status.HTTP_400_BAD_REQUEST)
            from Tracker.services.mes.lifecycle import start_execution
            machine, bad = self._chosen_machine(request)
            if bad is not None:
                return bad
            reason = request.data.get('override_reason')
            _, err = self._gated_start(request, lambda auth: start_execution(
                open_visit, request.user, authorizer=auth, reason=reason, machine=machine))
            if err is not None:
                return err
            open_visit.refresh_from_db()
            return Response(self.get_serializer(open_visit).data, status=status.HTTP_200_OK)
        if str(request.data.get('status', '')).upper() == 'IN_PROGRESS':
            part = Parts.objects.filter(pk=request.data.get('part')).first() if request.data.get('part') else None  # tenant-safe: .objects auto-scopes to the request tenant
            step = Steps.objects.filter(pk=request.data.get('step')).first()
            machine, bad = self._chosen_machine(request)
            if bad is not None:
                return bad
            if machine is not None and step is not None:
                assert_machine_eligible(step, machine)
            self._chosen = machine
            if step is not None:
                # The one start decision, as on every start path: the floor (held/ended
                # WO, quarantined part, expired deviation, a reman unit awaiting
                # authorisation), then a repeat visit's revisit rule and competence —
                # one supervisor sign-in covers both.
                ctx = StartContext(
                    part=part, step=step,
                    work_order=part.work_order if part is not None and part.work_order_id else None,
                    operator=request.user,
                    visit_number=StepExecution.get_visit_count(part, step) + 1 if part is not None else 1,
                    machine=machine)
                reason = request.data.get('override_reason')

                def decide(auth):
                    # A refusal is kept for planning, on the visit this part would have
                    # (made for it if it has none; scheduling review item 11).
                    from Tracker.services.mes import start_refusals
                    from Tracker.services.mes.gates import StartRefused
                    from Tracker.services.mes.lifecycle import StartGateError
                    try:
                        return decide_start(ctx, authorizer=auth, reason=reason)
                    except (StartRefused, StartGateError) as exc:
                        start_refusals.record(exc, part=part, step=step)
                        raise

                decision, err = self._gated_start(request, decide)
                if err is not None:
                    return err
                self._pending_start = decision
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        # Let the tenant-aware base assign tenant + save first, then stamp the
        # authorization snapshot computed by create()'s gate.
        super().perform_create(serializer)
        execution = serializer.instance
        fields = []
        # Started by whoever started it — as start_execution assigns on an existing
        # PENDING row. A first start (an unstarted part, no execution yet) left
        # assigned_to empty: the traveler showed no operator, and the qualified-operator
        # gate could refuse work a qualified operator had done (Operator walk 2026-10-21).
        if execution.status == 'IN_PROGRESS' and execution.assigned_to_id is None:
            execution.assigned_to = self.request.user
            fields.append('assigned_to')
        decision = getattr(self, '_pending_start', None)
        if decision is not None:
            execution.training_authorization = decision.snapshot
            fields.append('training_authorization')
        if fields:
            execution.save(update_fields=fields)
        # What every other way of opening and starting a visit does (the engine's
        # creators in parts.py, lifecycle.start_execution). A first Start Work on a new
        # order's step 1 came here and skipped them: the order stayed Pending while
        # worked, a rule-sampled substep with no decision read as deselected (the
        # sampled inspection was never required), a received core's teardown didn't
        # begin, and the visit's machine wasn't recorded (hunt 2026-11-05).
        if execution.part_id:
            from Tracker.services.dwi.sampling_decisions import evaluate_substep_sampling
            from Tracker.services.mes.parts import _stamp_production_equipment
            evaluate_substep_sampling(execution)
            # The machine chosen at Start Work, else the one planned.
            chosen = getattr(self, '_chosen', None)
            if chosen is not None:
                from Tracker.services.mes.gates import record_machine
                record_machine(execution, chosen)
            else:
                _stamp_production_equipment(execution)
        # Logged after the machine is stamped: a Per Equipment first piece reads it.
        if decision is not None:
            from Tracker.services.mes.gates import record_start
            record_start(execution, decision, by=self.request.user)
        if execution.status == 'IN_PROGRESS':
            from Tracker.services.mes.work_order import mark_started
            mark_started(execution.subject_work_order)
            if execution.part_id:
                from Tracker.services.reman.core_steps import on_step_started
                on_step_started(execution.part, self.request.user)
                # The unit is started — In Progress, as start_execution makes it. This
                # path (a first Start Work) skipped it and left the unit Pending (walk
                # 2026-11-30).
                from Tracker.services.mes.lifecycle import mark_part_started
                mark_part_started(execution.part)

    def _open_visit(self, request):
        """The part's open visit at the step the request names, or None."""
        part_id, step_id = request.data.get('part'), request.data.get('step')
        if not part_id or not step_id:
            return None
        return (StepExecution.objects.open()  # tenant-safe: .objects auto-scopes
                .filter(part_id=part_id, step_id=step_id,
                        status__in=['PENDING', 'CLAIMED', 'IN_PROGRESS'])
                .order_by('-entered_at').first())

    def _chosen_machine(self, request):
        """The production machine chosen at Start Work (`equipment`), or None; a 400
        response for an id that isn't one of this company's machines."""
        machine_id = request.data.get('equipment')
        if not machine_id:
            return None, None
        from Tracker.models import Equipments
        machine = Equipments.objects.filter(pk=machine_id, archived=False).first()  # tenant-safe: .objects auto-scopes
        if machine is None:
            return None, Response({'detail': "That machine wasn't found."},
                                  status=status.HTTP_400_BAD_REQUEST)
        return machine, None

    def update(self, request, *args, **kwargs):
        # Flipping an existing row to IN_PROGRESS is the same "operator takes up the
        # work" transition as claim, so it IS that transition: lifecycle.start_execution
        # — the start decision, the reassignment it may make, and the start's side
        # effects (work order started, teardown begun, load carried). Any other status
        # change is refused by the serializer: visits move through their actions.
        from Tracker.services.mes.lifecycle import start_execution
        execution = self.get_object()
        new_status = str(request.data.get('status', '')).upper()
        if new_status == 'IN_PROGRESS' and execution.status != 'IN_PROGRESS':
            reason = request.data.get('override_reason')
            machine, bad = self._chosen_machine(request)
            if bad is not None:
                return bad
            _, err = self._gated_start(
                request, lambda auth: start_execution(execution, request.user,
                                                      authorizer=auth, reason=reason,
                                                      machine=machine))
            if err is not None:
                return err
            rest = {k: v for k, v in request.data.items()
                    if k not in ('status', 'override_reason', 'override_email',
                                 'override_password', 'override_signature', 'equipment')}
            if not rest:
                execution.refresh_from_db()
                return Response(self.get_serializer(execution).data)
            serializer = self.get_serializer(execution, data=rest, partial=True)
            serializer.is_valid(raise_exception=True)
            self.perform_update(serializer)
            return Response(serializer.data)
        return super().update(request, *args, **kwargs)

    @extend_schema(
        responses={200: WIPSummarySerializer(many=True)},
        description="Get WIP summary grouped by step for a process"
    )
    @action(detail=False, methods=['get'])
    def wip_summary(self, request):
        """
        GET /step-executions/wip_summary/?process=1

        Returns WIP counts grouped by step for monitoring dashboards.
        Shows how many parts are pending vs in-progress at each step.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.db.models import Count, Q
        from Tracker.models import Processes, ProcessStep

        process_id = request.query_params.get('process')
        if not process_id:
            return Response(
                {"detail": "process query parameter is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        # The process through the tenant-scoped queryset first: ProcessStep is a plain
        # model, so a lookup by the request's id alone reads any tenant's route.
        try:
            process = Processes.objects.filter(pk=process_id).first()  # tenant-safe: .objects auto-scopes
        except (ValueError, DjangoValidationError):
            process = None
        if process is None:
            return Response({"detail": "Process not found."}, status=status.HTTP_404_NOT_FOUND)

        # Get steps via ProcessStep junction table with execution counts
        process_steps = ProcessStep.objects.filter(  # tenant-safe: scoped by the resolved process
            process=process
        ).select_related('step').annotate(
            # Through the relation: open-visit-ok — StepExecution.open's rule across the FK.
            pending_count=Count(
                'step__executions',
                filter=Q(step__executions__status='PENDING', step__executions__exited_at__isnull=True,
                         step__executions__archived=False)
            ),
            in_progress_count=Count(   # open-visit-ok: across the FK, as above
                'step__executions',
                filter=Q(step__executions__status='IN_PROGRESS', step__executions__exited_at__isnull=True,
                         step__executions__archived=False)
            ),
        ).order_by('order')

        result = []
        for ps in process_steps:
            result.append({
                'step_id': ps.step.id,
                'step_name': ps.step.name,
                'step_order': ps.order,
                'is_decision_point': ps.step.is_decision_point,
                'pending_count': ps.pending_count,
                'in_progress_count': ps.in_progress_count,
                'total_active': ps.pending_count + ps.in_progress_count,
            })

        serializer = WIPSummarySerializer(result, many=True)
        return Response(serializer.data)

    @extend_schema(
        responses={200: StepExecutionListSerializer(many=True)},
        description="Get all active WIP at a specific step"
    )
    @action(detail=False, methods=['get'])
    def wip_at_step(self, request):
        """
        GET /step-executions/wip_at_step/?step=1

        Returns all parts currently at a specific step.
        Useful for step-level work queues.
        """
        step_id = request.query_params.get('step')
        if not step_id:
            return Response(
                {"detail": "step query parameter is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        queryset = self.get_queryset().open().filter(
            step_id=step_id,
            status__in=['PENDING', 'IN_PROGRESS']
        )

        serializer = StepExecutionListSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        parameters=[
            OpenApiParameter('work_order', OpenApiTypes.UUID, required=False,
                             description="Only this work order's work."),
            OpenApiParameter('everyone', OpenApiTypes.BOOL, required=False,
                             description="Everyone's work, not just mine. Needs "
                                         "reassign_stepexecution (a supervisor)."),
            OpenApiParameter('off_clock', OpenApiTypes.BOOL, required=False,
                             description="Only work whose holder is off the clock."),
        ],
        responses={200: InFlightSerializer},
        description="Work started and not finished, to pick it up again (Operator Home's "
                    "Resume, a work order's Continue work): started step visits not done on "
                    "the holder's side, and loads not yet completed, most recently started "
                    "first — plus how many started visits are done and waiting on someone "
                    "else. The current user's own, unless a supervisor asks for everyone's.",
    )
    @action(detail=False, methods=['get'], url_path='in-flight', pagination_class=None)
    def in_flight(self, request):
        from rest_framework.exceptions import PermissionDenied
        from Tracker.serializers.mes_lite import InFlightSerializer
        from Tracker.services.mes.in_flight import in_flight
        flag = lambda name: request.query_params.get(name) in ('1', 'true', 'True')  # noqa: E731
        everyone = flag('everyone')
        if everyone and not request.user.has_tenant_perm('reassign_stepexecution', self.tenant):
            raise PermissionDenied("Only a supervisor sees everyone's work in progress.")
        result = in_flight(self.tenant, user=request.user, everyone=everyone,
                           work_order_id=request.query_params.get('work_order') or None,
                           off_clock=flag('off_clock'))
        return Response(InFlightSerializer(result).data)

    @extend_schema(
        responses={200: inline_serializer(name='HandOffCandidate', many=True, fields={
            'user_id': serializers.IntegerField(),
            'name': serializers.CharField(),
            'trained': serializers.BooleanField(),
            'at_station': serializers.BooleanField(),
            'revisit_refusal': serializers.CharField(allow_blank=True),
        })},
        description="Who this step can be handed to: active staff who record substeps, "
                    "not its holder, not customer or read-only accounts. Those the step's "
                    "repeat-visit rule refuses last (with why), then trained for the step, "
                    "then rostered at its station.",
    )
    @action(detail=True, methods=['get'], url_path='hand-off-candidates', pagination_class=None)
    def hand_off_candidates(self, request, pk=None):
        from dataclasses import asdict
        from Tracker.services.mes.in_flight import hand_off_candidates
        return Response([asdict(c) for c in hand_off_candidates(self.get_object())])

    @extend_schema(
        request=inline_serializer(name='ReassignStepRequest', fields={
            'to': serializers.IntegerField(help_text="Who will hold the step: yourself to take it over."),
            'reason': serializers.CharField(),
        }),
        responses={
            200: StepExecutionSerializer,
            400: inline_serializer(name='ReassignStepError', fields={
                'detail': serializers.CharField(),
                'missing_training': serializers.ListField(child=serializers.CharField(), required=False),
            }),
        },
        description="A supervisor takes over a step in progress (`to` = themselves) or "
                    "hands it to a named operator, with a reason. The step keeps its "
                    "status and draft. Whoever ends up holding it must be trained for it, "
                    "or the supervisor handing it on authorizes the training override.",
    )
    @action(detail=True, methods=['post'], url_path='reassign')
    def reassign(self, request, pk=None):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from Tracker.models import User
        from Tracker.services.mes.lifecycle import NotQualified, reassign_execution

        from Tracker.services.core.tenant_membership import tenant_user_q
        execution = self.get_object()
        # A member of this tenant (not only by home tenant: 57b); reassign_execution
        # checks they do floor work here.
        to = User.objects.filter(tenant_user_q(self.tenant), pk=request.data.get('to'),
                                 is_active=True).first()
        if to is None:
            return Response({'detail': "Pick who takes the step."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            reassign_execution(execution, by=request.user, to=to, reason=request.data.get('reason'))
        except NotQualified as e:
            names = [m.get('training', '') for m in e.missing if isinstance(m, dict)]
            who = "You aren't" if to.id == request.user.id else f"{to.get_full_name() or to.get_username()} isn't"
            if to.id == request.user.id:
                path = "A second person can authorize you through Start Work's supervisor override."
            elif request.user.has_tenant_perm('override_training_gate', self.tenant):
                # They hold the override, but a hand-off authorizes training only on a
                # step in progress: Start Work is the path for one not started.
                path = "The step hasn't started: authorize them at Start Work with the supervisor override."
            else:
                path = "Handing it to them needs the training override."
            return Response({
                'detail': f"{who} trained for this step"
                          + (f" (missing: {', '.join(n for n in names if n)})" if any(names) else "")
                          + ". " + path,
                'missing_training': names,
            }, status=status.HTTP_400_BAD_REQUEST)
        except DjangoValidationError as e:
            return Response({'detail': '; '.join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)
        execution.refresh_from_db()
        return Response(StepExecutionSerializer(execution, context={'request': request}).data)

    @extend_schema(
        responses={200: StepExecutionListSerializer(many=True)},
        description="Get current operator's assigned work"
    )
    @action(detail=False, methods=['get'])
    def my_workload(self, request):
        """
        GET /step-executions/my_workload/

        Returns all active step executions assigned to the current user.
        Used for operator work queue / inbox. Paginated to match the schema
        (spectacular paginates list actions on a paginated viewset) and the rest
        of the list endpoints — the FE client expects the {results: [...]} shape.
        """
        queryset = self.get_queryset().open().filter(
            assigned_to=request.user,
            status__in=['PENDING', 'IN_PROGRESS']
        ).order_by('entered_at')
        # Run the viewset's filter backends so callers can narrow the surface —
        # e.g. `?step__work_center__kind=PRODUCTION` for the operator home's
        # In-progress tile. See Documents/WORK_CENTER_DESIGN.md.
        queryset = self.filter_queryset(queryset)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = StepExecutionListSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = StepExecutionListSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(responses={200: inline_serializer(
        name="MyDay",
        fields={
            "completed_today": serializers.IntegerField(),
            "flagged_today": serializers.IntegerField(),
            "last_finished": inline_serializer(name="MyLastFinished", allow_null=True, fields={
                "execution_id": serializers.UUIDField(),
                "step_name": serializers.CharField(),
                "step_id": serializers.UUIDField(),
                "part_id": serializers.UUIDField(allow_null=True),
                "part_erp_id": serializers.CharField(allow_null=True),
                "work_order_id": serializers.UUIDField(allow_null=True),
                "finished_at": serializers.DateTimeField(),
                # The part hasn't moved past it, so the Parts rollback would undo it.
                "undoable": serializers.BooleanField(),
                # Past the undo window, or the step always wants approval.
                "undo_needs_approval": serializers.BooleanField(),
            }),
        })})
    @action(detail=False, methods=['get'])
    def my_day(self, request):
        """The signed-in operator's day: steps they completed today and quality reports
        they raised today (plant clock), plus their last completed step for the undo
        strip (services/mes/operator_day.py)."""
        from Tracker.services.mes.operator_day import my_day
        return Response(my_day(self.tenant, request.user))

    @extend_schema(
        responses={200: StepExecutionSerializer(many=True)},
        description="Get visit history for a part at a specific step"
    )
    @action(detail=False, methods=['get'])
    def part_step_history(self, request):
        """
        GET /step-executions/part_step_history/?part=1&step=2

        Returns all visits for a part at a specific step.
        Useful for tracking rework cycles.
        """
        part_id = request.query_params.get('part')
        step_id = request.query_params.get('step')

        if not part_id:
            return Response(
                {"detail": "part query parameter is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        queryset = self.get_queryset().filter(part_id=part_id)
        if step_id:
            queryset = queryset.filter(step_id=step_id)

        queryset = queryset.order_by('entered_at')
        serializer = StepExecutionSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        request=inline_serializer(
            name="ClaimStepInput",
            fields={
                'override_email': serializers.CharField(
                    required=False,
                    help_text="Authorizing supervisor's login email (second-person override).",
                ),
                'override_password': serializers.CharField(
                    required=False,
                    help_text="Authorizing supervisor's password - verified, never stored.",
                ),
                'override_reason': serializers.CharField(
                    required=False,
                    help_text="Required when overriding. Logged on the execution.",
                ),
                'equipment': serializers.UUIDField(
                    required=False,
                    help_text="The production machine chosen at Start Work (one the step "
                              "runs on). Without it, the machine planned now.",
                ),
            }
        ),
        responses={200: StepExecutionSerializer}
    )
    @action(detail=True, methods=['post'])
    def claim(self, request, pk=None):
        """
        POST /step-executions/{id}/claim/

        Operator claims a pending step execution.
        Sets assigned_to to current user and status to in_progress.

        This is the transition an operator takes when they pick up a step —
        the DWI runtime routes every Start-Work resume through here, so it is the
        real authorization point. Two second-person gates apply, both cleared by
        one supervisor re-authentication (`override_email` + `override_password`
        + `override_reason`):
          - Reassignment: a ticket already assigned to a DIFFERENT operator is
            blocked (409 `assigned_to_other`); a supervisor can reassign it.
          - Competence: an unqualified operator is blocked (409); a supervisor
            can override.
        The transition + both gates live in `services/mes/lifecycle.start_execution`;
        this action only verifies the supervisor and translates errors. Both are
        logged on the execution's `training_authorization` snapshot.
        """
        from Tracker.services.mes.lifecycle import start_execution

        execution = self.get_object()

        if execution.status == 'COMPLETED':
            return Response(
                {"detail": "Cannot claim a completed execution"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Delegate the transition + reassignment/competence gates to the
        # lifecycle service; a supervisor is only consulted if it's blocked.
        reason = request.data.get('override_reason')
        machine, bad = self._chosen_machine(request)
        if bad is not None:
            return bad
        _, err = self._gated_start(
            request,
            lambda auth: start_execution(
                execution, request.user, authorizer=auth, reason=reason, machine=machine,
            ),
        )
        if err is not None:
            return err

        serializer = StepExecutionSerializer(execution)
        return Response(serializer.data)

    @extend_schema(
        responses={200: OpenApiTypes.OBJECT},
        description="The execution's stored captures as {substep_id: {node_id: response}} "
                    "— the read-side inverse of substep submit, so the runtime hydrates "
                    "prior work from the server (source of truth) instead of starting blank.",
    )
    @action(detail=True, methods=['get'], url_path='capture-state')
    def capture_state(self, request, pk=None):
        from Tracker.services.dwi.operator_capture import build_capture_state
        return Response(build_capture_state(self.get_object()))

    @extend_schema(
        request=inline_serializer(name='CaptureDraftRequest', fields={
            'substep': serializers.UUIDField(),
            'responses': serializers.DictField(),
        }),
        responses={
            200: inline_serializer(name='CaptureDraftResponse', fields={
                'saved_substeps': serializers.ListField(child=serializers.CharField()),
            }),
            400: inline_serializer(name='CaptureDraftError', fields={
                'detail': serializers.CharField(),
            }),
            403: inline_serializer(name='CaptureDraftRefused', fields={
                'detail': serializers.CharField(),
            }),
        },
        description="Save one substep's work in progress, so the step resumes where the "
                    "operator left off. Records nothing official — that happens at "
                    "Complete step, through substep submit. Once the step is someone's, "
                    "only they may save to it (403 otherwise).",
    )
    @action(detail=True, methods=['post'], url_path='save-draft')
    def save_draft(self, request, pk=None):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from Tracker.models import Substep
        from rest_framework.generics import get_object_or_404
        from Tracker.services.dwi.operator_capture import save_capture_draft

        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

        execution = self.get_object()
        substep = get_object_or_404(Substep, pk=request.data.get('substep'))
        try:
            draft = save_capture_draft(execution, substep, request.data.get('responses') or {},
                                       by=request.user)
        except DjangoPermissionDenied as e:
            return Response({'detail': str(e)}, status=status.HTTP_403_FORBIDDEN)
        except DjangoValidationError as e:
            return Response({'detail': '; '.join(e.messages)},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response({'saved_substeps': sorted(draft)})

    @extend_schema(
        parameters=[OpenApiParameter(
            'parts', OpenApiTypes.STR,
            description="Comma-separated part ids to check the current user against.",
        )],
        responses={200: inline_serializer(
            name="WorkAuthorization",
            fields={
                'results': serializers.ListField(child=inline_serializer(
                    name="WorkAuthorizationRow",
                    fields={
                        'part': serializers.UUIDField(),
                        'step': serializers.UUIDField(allow_null=True),
                        'authorized': serializers.BooleanField(),
                        'missing': serializers.ListField(child=serializers.DictField()),
                    },
                )),
            },
        )},
        description="Per-part training authorization for the current user - the "
                    "Start-Work pre-flight gate (so unqualified parts can be marked "
                    "before launch, not just blocked on click).",
    )
    @action(detail=False, methods=['get'])
    def work_authorization(self, request):
        """
        GET /step-executions/work_authorization/?parts=<id>,<id>

        For each part, resolve its current step (+ the WorkOrder's process) and
        run the training authorization check for the CURRENT user. Memoized per
        (step, process) so a tote of parts at one station is one check, not N.
        An unqualified part is resolved by a second-person supervisor override at
        Start (see the claim / create gate), so no per-user flag is returned here.
        """
        from Tracker.services.training import check_training_authorization

        ids = [p for p in (request.query_params.get('parts') or '').split(',') if p]
        parts = Parts.objects.filter(pk__in=ids).select_related('step', 'work_order__process')

        cache: dict = {}
        results = []
        for part in parts:
            step = part.step
            if step is None:
                results.append({'part': str(part.id), 'step': None, 'authorized': True, 'missing': []})
                continue
            process = getattr(getattr(part, 'work_order', None), 'process', None)
            key = (step.id, getattr(process, 'id', None))
            if key not in cache:
                cache[key] = check_training_authorization(request.user, step, process=process).to_dict()
            snap = cache[key]
            results.append({
                'part': str(part.id),
                'step': str(step.id),
                'authorized': snap['authorized'],
                'missing': snap['missing'],
            })

        return Response({'results': results})

    @extend_schema(
        responses={200: inline_serializer(
            name="StepDurationStats",
            fields={
                'step_id': serializers.UUIDField(),
                'step_name': serializers.CharField(),
                'avg_duration_seconds': serializers.FloatField(),
                'min_duration_seconds': serializers.FloatField(),
                'max_duration_seconds': serializers.FloatField(),
                'completed_count': serializers.IntegerField(),
            }
        )},
        description="Get duration statistics for steps in a process"
    )
    @action(detail=False, methods=['get'])
    def duration_stats(self, request):
        """
        GET /step-executions/duration_stats/?process=1

        Returns duration statistics for completed step executions.
        Useful for process optimization and capacity planning.
        """
        from django.db.models import Avg, Min, Max, Count, F, ExpressionWrapper, DurationField

        process_id = request.query_params.get('process')
        if not process_id:
            return Response(
                {"detail": "process query parameter is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        stats = StepExecution.objects.filter(
            step__process_memberships__process_id=process_id,
            status='COMPLETED',
            exited_at__isnull=False
        ).values(
            'step__id', 'step__name'
        ).annotate(
            duration=ExpressionWrapper(
                F('exited_at') - F('entered_at'),
                output_field=DurationField()
            )
        ).values(
            'step__id', 'step__name'
        ).annotate(
            avg_duration=Avg(F('exited_at') - F('entered_at')),
            min_duration=Min(F('exited_at') - F('entered_at')),
            max_duration=Max(F('exited_at') - F('entered_at')),
            completed_count=Count('id'),
        ).order_by('step__id')

        result = []
        for s in stats:
            result.append({
                'step_id': s['step__id'],
                'step_name': s['step__name'],
                'avg_duration_seconds': s['avg_duration'].total_seconds() if s['avg_duration'] else None,
                'min_duration_seconds': s['min_duration'].total_seconds() if s['min_duration'] else None,
                'max_duration_seconds': s['max_duration'].total_seconds() if s['max_duration'] else None,
                'completed_count': s['completed_count'],
            })

        return Response(result)


# What ProcessStepSerializer / StepEdgeSerializer read for every step and edge of a
# process. Without it each step costs ~12 queries (a gate flag is a requirements walk)
# and each edge two — the Processes list ran thousands (slow-page review, 2026-12-02).
# String paths, not Prefetch(queryset=Steps.objects…), so the steps load through the
# same manager the plain prefetch used.
PROCESS_GRAPH_PREFETCH = (
    "process_steps__step__requirements",
    "process_steps__step__part_type",
    "process_steps__step__timing",
    "process_steps__step__outside_supplier",
    "process_steps__step__repair_code",
    "step_edges__from_step",
    "step_edges__to_step",
)


def _destroy_process(instance):
    """Deleting a DRAFT is a draft dying: processes.archive_draft, which also takes the
    step versions forked only for it off the line — deleted plainly, they stayed current
    and out-versioned the steps in force (sibling sweep 12/15, 9). Anything else is
    archived as before (the approval lock refuses what may not go)."""
    from Tracker.models import ProcessStatus
    from Tracker.services.mes.processes import archive_draft
    if instance.status == ProcessStatus.DRAFT:
        archive_draft(instance)
    else:
        instance.delete()


class ProcessViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    queryset = Processes.unscoped.all()
    serializer_class = ProcessesSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ["part_type", "status", "is_disassembly", "is_remanufactured"]
    search_fields = ["name", "part_type__name"]
    ordering_fields = ["created_at", "updated_at", "name", "status"]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Processes.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        if self.request.query_params.get('for_new_work') in ('true', '1'):
            # Pickers that create work: approved, in force, not a temporary change's
            # version (the same rule as Processes.get_available / new_work_refusal).
            qs = qs.filter(status='APPROVED', archived=False, is_temporary=False)
        return qs.select_related("part_type").prefetch_related(*PROCESS_GRAPH_PREFETCH)

    @extend_schema(parameters=[OpenApiParameter(
        'for_new_work', bool, required=False,
        description='Only processes new work may run: approved, in force, not a temporary change.')])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def _include_archived(self):
        # See ProcessWithStepsViewSet._include_archived — a retrieve-by-pk
        # of a superseded (archived) process version must still resolve so
        # WorkOrders pinned to a historical version can load their spec.
        if self.action == 'retrieve':
            return True
        return super()._include_archived()

    def perform_destroy(self, instance):
        _destroy_process(instance)

    @extend_schema(
        description=(
            "Create a new revision of an APPROVED or DEPRECATED process. "
            "Returns the new DRAFT with incremented version. Children "
            "(ProcessStep, StepEdge, current Documents) are copied."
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
        responses={201: ProcessesSerializer},
    )
    @action(detail=True, methods=['post'], url_path='revisions')
    def create_revision(self, request, pk=None):
        """Create a new version of this process.

        PATCH on an APPROVED process is blocked by the serializer's
        editability gate; this endpoint is the explicit "create a new
        revision" path. Returns 201 with the new DRAFT.
        """
        from Tracker.services.mes.processes import create_new_process_version

        process = self.get_object()
        change_description = request.data.get('change_description', '')

        try:
            new_version = create_new_process_version(
                process,
                user=request.user,
                change_description=change_description,
            )
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            ProcessesSerializer(new_version, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema(parameters=[
    OpenApiParameter(name="part_type", type=str, location=OpenApiParameter.QUERY, required=False,
                     description="Filter processes by associated part type UUID"), ])
class PartTypeViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin, viewsets.ModelViewSet):
    """
    Part Types CRUD with CSV import/export support.

    Import/Export endpoints (auto-configured from model):
    - GET /import-template/ - Download import template (CSV or Excel)
    - POST /import/ - Import data from CSV/Excel file
    - GET /export/ - Export filtered data to CSV/Excel
    """
    queryset = PartTypes.unscoped.all()
    serializer_class = PartTypesSerializer
    # A buyer edits sourcing without the authoring perm (change_parttypes): the action's
    # own perm is its sole gate.
    action_permissions = {'sourcing': ['change_parttype_sourcing']}
    crud_exempt_actions = {'sourcing'}
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, OrderingFilter]
    ordering_fields = ['created_at', 'name', 'updated_at', 'ID_prefix']
    ordering = ['-created_at']
    search_fields = ["name", "ID_prefix"]
    filterset_fields = ['name', 'requires_supplier_qualification', 'requires_part_approval',
                        'can_buy']

    @extend_schema(request=PartTypeSourcingSerializer, responses={200: PartTypesSerializer},
                   description=("A part type's preferred supplier, its lead time and the "
                                "safety stock — edited in place, not as a new version."))
    @action(detail=True, methods=['patch'], url_path='sourcing')
    def sourcing(self, request, pk=None):
        part_type = self.get_object()
        ser = PartTypeSourcingSerializer(part_type, data=request.data, partial=True,
                                         context=self.get_serializer_context())
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(PartTypesSerializer(part_type, context=self.get_serializer_context()).data)

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return PartTypes.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs

    @extend_schema(
        description="Lightweight endpoint for dropdown/combobox selections",
        # pagination_class=None on the action below, so many=True generates a
        # plain array rather than this viewset's pagination envelope -- which is
        # what the handler actually returns. Same pattern as
        # integrations.catalog.
        responses={200: PartTypeSelectSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def select(self, request):
        """Return lightweight part type data for dropdown selections."""
        queryset = self.filter_queryset(self.get_queryset())
        serializer = PartTypeSelectSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        description="Aggregate quality rollup for a part type: inspection "
                    "pass/fail + FPY, open dispositions/CAPAs, defect Pareto, "
                    "recent failures, and a 30-day FPY trend.",
        responses={200: inline_serializer(
            name="PartTypeQualitySummary",
            fields={
                "parts_total": serializers.IntegerField(),
                "reports": serializers.DictField(),
                "open": serializers.DictField(),
                "defect_pareto": serializers.ListField(child=serializers.DictField()),
                "spc": serializers.ListField(child=serializers.DictField()),
                "recent_failures": serializers.ListField(child=serializers.DictField()),
                "fpy_trend": serializers.ListField(child=serializers.DictField()),
            },
        )},
    )
    @action(detail=True, methods=['get'], url_path='quality-summary')
    def quality_summary(self, request, pk=None):
        """Aggregate this part type's quality data across all its parts.

        Scoped via `QualityReports.part.part_type`. Honors per-user access via
        `qs_for_user` (export-control / classification / relationship filtering).
        """
        import math
        from datetime import timedelta
        from django.utils import timezone
        from django.db.models import Count, F, Q
        from django.db.models.functions import TruncDate
        from Tracker.models import (
            QualityReports, QualityErrorsList, Parts, QuarantineDisposition, CAPA,
            MeasurementDefinition, MeasurementResult,
        )

        part_type = self.get_object()

        # The shop's own steps (of_process: not a customer return's receipt FAIL).
        all_reports = self.qs_for_user(QualityReports).live().of_process().filter(part__part_type=part_type)
        # A planned repair (REPAIR) is scoped work, not a first-pass failure: out of FPY
        # on both sides, and reported as its own "needed repair" rate.
        # A PENDING report has no result yet (decided): counted on its own, never as a not-pass.
        repair = all_reports.filter(status='REPAIR').count()
        pending = all_reports.filter(status='PENDING').count()
        reports = all_reports.decided().exclude(status='REPAIR')
        total = reports.count()
        passed = reports.filter(status='PASS').count()
        failed = reports.filter(status='FAIL').count()
        fpy = round(passed / total * 100, 1) if total else None
        repair_rate = round(repair / (total + repair) * 100, 1) if repair else None

        parts_total = self.qs_for_user(Parts).filter(part_type=part_type).count()

        open_dispositions = self.qs_for_user(QuarantineDisposition).open().filter(
            part__part_type=part_type,
        ).count()

        open_capas = self.qs_for_user(CAPA).open().filter(part__part_type=part_type).count()

        # Defect Pareto (top 8) — error types on FAIL reports for this part type.
        # Counted as the dashboard Pareto counts them: findings on the failed reports that
        # stand (QualityReportDefectQuerySet.counted_on).
        from Tracker.models import QualityReportDefect
        defect_counts = QualityReportDefect.objects.counted_on(reports.filter(status='FAIL')).tally_by_name()[:8]
        defect_pareto = [
            {'error_type': d['error_name'], 'count': d['count']} for d in defect_counts
        ]

        recent_failures = [
            {
                'id': str(r.id),
                'report_number': r.report_number,
                'created_at': r.created_at.isoformat(),
                'part': r.part.ERP_id if r.part else None,
                'step': r.step.name if r.step else None,
            }
            for r in reports.filter(status='FAIL').select_related('part', 'step').order_by('-created_at')[:5]
        ]

        # 30-day FPY trend (one point per day; null fpy on days with no data).
        # Plant days: bounded and bucketed on the plant's clock, not UTC's.
        from Tracker.services.core.clock import plant_midnight, plant_tz, tenant_today
        tz = plant_tz(self.tenant)
        end_date = tenant_today(self.tenant)
        start_date = end_date - timedelta(days=29)
        daily = reports.filter(
            created_at__gte=plant_midnight(start_date, tz=tz),
            created_at__lt=plant_midnight(end_date + timedelta(days=1), tz=tz),
        ).annotate(date=TruncDate('created_at', tzinfo=tz)).values('date').annotate(
            t=Count('id'), p=Count('id', filter=Q(status='PASS')),
        )
        by_date = {d['date']: d for d in daily}
        fpy_trend = []
        cur = start_date
        while cur <= end_date:
            s = by_date.get(cur)
            t = s['t'] if s else 0
            p = s['p'] if s else 0
            fpy_trend.append({
                'date': cur.isoformat(),
                'label': cur.strftime('%b %d'),
                'fpy': round(p / t * 100, 1) if t else None,
                'total': t,
            })
            cur += timedelta(days=1)

        # SPC: measurement capability for this part type's numeric measurements,
        # top 8 by reading count. in_spec_pct from the stored is_within_spec flag;
        # Ppk (overall) computed from value spread vs nominal ± tolerance.
        meas_results = self.qs_for_user(MeasurementResult).filter(
            report__part__part_type=part_type, value_numeric__isnull=False,
            definition__type='NUMERIC',
        )
        top_defs = meas_results.values('definition').annotate(
            n=Count('id'),
        ).order_by('-n')[:8]
        def_ids = [r['definition'] for r in top_defs]
        defs_by_id = {
            d.id: d for d in self.qs_for_user(MeasurementDefinition).filter(id__in=def_ids)
        }
        spc = []
        for row in top_defs:
            d = defs_by_id.get(row['definition'])
            if d is None:
                continue
            rows = list(meas_results.filter(definition=d).values_list('value_numeric', 'is_within_spec'))
            vals = [float(v) for v, _ in rows]
            n = len(vals)
            if not n:
                continue
            in_spec = sum(1 for _, s in rows if s)
            mean = sum(vals) / n
            ppk = None
            capable = None
            nominal = float(d.nominal) if d.nominal is not None else None
            upper_tol = float(d.upper_tol) if d.upper_tol is not None else None
            lower_tol = float(d.lower_tol) if d.lower_tol is not None else None
            if n >= 2 and None not in (nominal, upper_tol, lower_tol):
                variance = sum((v - mean) ** 2 for v in vals) / (n - 1)
                std = math.sqrt(variance)
                if std > 0:
                    usl = nominal + upper_tol
                    lsl = nominal - lower_tol
                    ppk = round(min((usl - mean) / (3 * std), (mean - lsl) / (3 * std)), 2)
                    capable = ppk >= 1.33
            spc.append({
                'measurement_id': str(d.id),
                'label': d.label,
                'unit': d.unit or '',
                'n': n,
                'in_spec_pct': round(in_spec / n * 100, 1),
                'mean': round(mean, 4),
                'ppk': ppk,
                'capable': capable,
            })

        return Response({
            'parts_total': parts_total,
            'reports': {
                'total': total, 'passed': passed, 'failed': failed,
                'pending': pending, 'fpy': fpy,
                'repair': repair, 'repair_rate': repair_rate,
            },
            'open': {'dispositions': open_dispositions, 'capas': open_capas},
            'defect_pareto': defect_pareto,
            'spc': spc,
            'recent_failures': recent_failures,
            'fpy_trend': fpy_trend,
        })


class ProcessWithStepsViewSet(TenantScopedMixin, DataExportMixin, viewsets.ModelViewSet):
    queryset = Processes.unscoped.all()
    serializer_class = ProcessWithStepsSerializer
    # Taking a draft's own copy of a step is an edit of the process, not a create.
    action_permissions = {'draft_step': ['change_processes']}
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ["part_type", "status"]
    search_fields = ["name"]
    ordering_fields = ["created_at", "name", "status"]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Processes.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs.prefetch_related(*PROCESS_GRAPH_PREFETCH,
                                   "process_steps__step__sampling_ruleset__rules")

    def _include_archived(self):
        # A retrieve-by-pk must return the exact row even when it's an
        # archived (superseded) version. WorkOrders and execution records
        # legitimately pin to a historical process version; approving a
        # successor archives the predecessor, but the original spec must
        # stay fetchable for the traveller/flow view of in-flight WOs.
        # List/picker endpoints keep the default archived-excluding behavior.
        if self.action == 'retrieve':
            return True
        return super()._include_archived()

    def perform_destroy(self, instance):
        _destroy_process(instance)

    def create(self, request, *args, **kwargs):
        with transaction.atomic():
            return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            return super().update(request, *args, **kwargs)

    # ===== APPROVAL & DUPLICATION ACTIONS =====

    @extend_schema(
        description="List all approved processes available for work orders",
        parameters=[
            OpenApiParameter(name='part_type', type=OpenApiTypes.INT, description='Filter by part type ID')
        ],
        # pagination_class=None on the action below, so many=True generates a
        # plain array rather than this viewset's pagination envelope -- which is
        # what the handler actually returns. Same pattern as
        # integrations.catalog.
        responses={200: ProcessWithStepsSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def available(self, request):
        """Get all approved processes available for new work orders.

        Limited to the *current* APPROVED row per version chain.
        Predecessor versions stay in the database for audit (work
        orders that started against them still resolve), but they
        carry `archived=True` once a successor is approved and must
        not appear in the new-WO process picker — otherwise every
        process line shows N duplicate "Injector Reman" entries.
        """
        queryset = self.get_queryset().active_current().filter(
            status=ProcessStatus.APPROVED,
        )

        # Optional filter by part_type
        part_type_id = request.query_params.get('part_type')
        if part_type_id:
            queryset = queryset.filter(part_type_id=part_type_id)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        description="Submit a draft process for formal approval workflow. Creates an ApprovalRequest that must be approved before the process can be used.",
        request=inline_serializer(
            name='SubmitProcessForApprovalRequest',
            fields={'reason': serializers.CharField(required=False, help_text='Optional reason for approval request')}
        ),
        responses={200: inline_serializer(
            name='SubmitProcessForApprovalResponse',
            fields={
                'process': ProcessWithStepsSerializer(),
                'approval_request_id': serializers.UUIDField(),
                'approval_number': serializers.CharField(),
            }
        )}
    )
    @action(detail=True, methods=['post'])
    def submit_for_approval(self, request, pk=None):
        """Submit a draft process for formal approval workflow."""
        process = self.get_object()

        try:
            approval_request = process.submit_for_approval(user=request.user)
            serializer = self.get_serializer(process)
            return Response({
                'process': serializer.data,
                'approval_request_id': approval_request.id,
                'approval_number': approval_request.approval_number,
            })
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        description="Directly approve a draft process for production use, with no signatures. Refused in Regulated change-control mode (submit for approval instead) and for a draft that belongs to a process change request. Once approved, the process cannot be modified.",
        request=None,
        responses={200: ProcessWithStepsSerializer}
    )
    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Directly approve a draft process, where change control allows it."""
        from Tracker.services.mes.processes import approve_process_directly
        process = self.get_object()

        try:
            approve_process_directly(process, request.user)
            serializer = self.get_serializer(process)
            return Response(serializer.data)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        description="Mark an approved process as deprecated. It can still be used by existing work orders but won't appear for new ones.",
        request=None,
        responses={200: ProcessWithStepsSerializer}
    )
    @action(detail=True, methods=['post'])
    def deprecate(self, request, pk=None):
        """Deprecate a process."""
        process = self.get_object()

        try:
            process.deprecate()
            serializer = self.get_serializer(process)
            return Response(serializer.data)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        description="Create a copy of this process for customization. The copy starts as DRAFT.",
        request=inline_serializer(
            name='DuplicateProcessRequest',
            fields={'name_suffix': serializers.CharField(default=' (Copy)', required=False)}
        ),
        responses={201: ProcessWithStepsSerializer}
    )
    @action(detail=True, methods=['post'])
    def duplicate(self, request, pk=None):
        """Create a copy of this process for customization."""
        process = self.get_object()
        name_suffix = request.data.get('name_suffix', ' (Copy)')

        try:
            new_process = process.duplicate(user=request.user, name_suffix=name_suffix)
            serializer = self.get_serializer(new_process)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        description=(
            "The step row this draft edits for `step`: the same row when the draft already has "
            "it to itself, else one new copy for the draft (its measurements, sampling rules, "
            "training, machines, substeps and documents with it). Call before editing anything "
            "on a step of a draft, so the process's other versions keep theirs. Repeat calls "
            "return the draft's copy; they don't copy again."
        ),
        request=inline_serializer(name='DraftStepRequest', fields={'step': serializers.UUIDField()}),
        responses={200: inline_serializer(name='DraftStepResponse', fields={
            'step': serializers.UUIDField(),
            'copied': serializers.BooleanField(),
        })},
    )
    @action(detail=True, methods=['post'], url_path='draft-step')
    def draft_step(self, request, pk=None):
        from Tracker.services.mes.steps import step_for_draft
        process = self.get_object()
        # tenant-safe: SecureManager scopes Steps to the request's tenant.
        step = Steps.objects.filter(pk=request.data.get('step')).first()
        if step is None:
            return Response({"error": "No such step."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            owned = step_for_draft(step, process, user=request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"step": str(owned.pk), "copied": owned.pk != step.pk})


# ===== EQUIPMENT VIEWSETS =====

class EquipmentSelectViewSet(TenantScopedMixin, viewsets.ReadOnlyModelViewSet):
    queryset = Equipments.unscoped.all()
    serializer_class = EquipmentsSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Equipments.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        # calibration_status reads the type and the latest calibration per row.
        return qs.select_related('equipment_type').prefetch_related('calibration_records')


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter(
    name='requires_calibration', type=bool, required=False,
    description="true: only equipment that requires calibration (its own setting or its type's).")]))
class EquipmentViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                      viewsets.ModelViewSet):
    queryset = Equipments.unscoped.all()
    serializer_class = EquipmentsSerializer
    # A row is matched on its serial number, then its name; `equipment_type` is found by
    # name. Content edits version and status/scheduling edits save in place, as the API's
    # do. `operating_shifts` is not imported or exported: EquipmentsSerializer doesn't show it.
    csv_import_serializer = create_import_serializer_for_model(
        Equipments, lookup_fields=['id', 'serial_number', 'name'],
        base=VersionedLikeTheAPIImport)
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_fields = ["equipment_type", "status", "location"]
    ordering_fields = ["name", "equipment_type__name", "serial_number", "status", "location__name", "updated_at", "created_at"]
    ordering = ["name"]  # Alphabetical by default
    search_fields = ["name", "serial_number", "location__name"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Equipments.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        # The list shows current versions only (as WorkCenter / TrainingType do); an
        # old version stays retrievable by id, since history points at it.
        if self.action == 'list':
            qs = qs.filter(is_current_version=True)
            # ?requires_calibration=true — the gauges a calibration record can be for.
            if self.request.query_params.get('requires_calibration') == 'true':
                from django.db.models import Q
                qs = qs.filter(
                    Q(equipment_type__requires_calibration=True) | Q(_requires_calibration_override=True)
                ).exclude(_requires_calibration_override=False)
        return qs.select_related('equipment_type', 'location').prefetch_related('calibration_records')

    def perform_destroy(self, instance):
        """Deleting a machine archives it and its step eligibility (the service), not
        the machine alone — its affinities kept it schedulable."""
        from Tracker.services.mes.equipment import archive_equipment
        archive_equipment(instance, user=self.request.user)


class EquipmentTypeViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                           viewsets.ModelViewSet):
    queryset = EquipmentType.unscoped.all()
    serializer_class = EquipmentTypeSerializer
    # A row is matched on its name. Content edits version, as the API's do.
    csv_import_serializer = create_import_serializer_for_model(
        EquipmentType, lookup_fields=['id', 'name'], base=VersionedLikeTheAPIImport)
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_fields = ["name"]
    ordering_fields = ["id", "name"]
    ordering = ["name"]
    search_fields = ["name"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return EquipmentType.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs


class OutsideProcessShipmentViewSet(TenantScopedMixin, DataExportMixin, viewsets.ModelViewSet):
    """Outside-processing (subcontract) shipments — Flow B.

    List/retrieve are plain CRUD; the lifecycle (send-out, receive-back, and the
    return-inspection accept/reject) runs through the actions below, which delegate
    to services.mes.outside_process. The return inspection is a QualityReports keyed
    to the shipment and runs the same DWI receiving runtime as incoming lots.
    """
    queryset = OutsideProcessShipment.unscoped.select_related('supplier', 'step', 'work_order')
    serializer_class = OutsideProcessShipmentSerializer
    filter_backends = [DjangoFilterBackend, OrderingFilter, filters.SearchFilter]
    search_fields = ['shipment_number', 'reference', 'supplier__name']
    filterset_fields = ['status', 'supplier', 'step', 'work_order']
    ordering_fields = ['shipped_at', 'returned_at', 'shipment_number']
    ordering = ['-shipped_at']

    action_permissions = {
        'send_out': ['add_outsideprocessshipment'],
        'receive_back': ['change_outsideprocessshipment'],
        # A return's accept / reject is a receiving inspection decision: the inspector's
        # permission, as for a purchased lot (ruling 2026-12-17).
        'accept': ['change_outsideprocessshipment', 'inspect_materiallot'],
        'reject': ['change_outsideprocessshipment', 'inspect_materiallot'],
        'accept_incomplete': ['change_outsideprocessshipment', 'inspect_materiallot'],
        # Finishing the return's sample with the lot's tools (user decision 2026-12-21).
        'record_bulk': ['change_outsideprocessshipment', 'inspect_materiallot'],
        'record_units': ['change_outsideprocessshipment', 'inspect_materiallot'],
    }
    # receive_back/accept/reject mutate an existing shipment → gated solely by
    # change_ (above), not the POST→add CRUD default. send_out genuinely creates,
    # so it stays non-exempt (add_ is correct there).
    crud_exempt_actions = {'receive_back', 'accept', 'reject', 'accept_incomplete',
                           'record_bulk', 'record_units'}

    def perform_destroy(self, instance):
        refusal = outside_process.delete_refusal(instance)
        if refusal:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'detail': refusal})
        super().perform_destroy(instance)

    def _qr_response(self, report, status_code=status.HTTP_200_OK):
        return Response(QualityReportsSerializer(report, context={'request': self.request}).data,
                        status=status_code)

    def _return_report(self, shipment):
        # The live one: a superseded or archived report isn't the inspection to decide.
        return shipment.quality_reports.all().live().order_by('-created_at').first()

    @extend_schema(
        request=inline_serializer(name="SendPartsOutRequest", fields={
            "step": serializers.UUIDField(),
            "part_ids": serializers.ListField(child=serializers.UUIDField()),
            "supplier": serializers.UUIDField(required=False),
            "reference": serializers.CharField(required=False, allow_blank=True),
        }),
        responses={201: OutsideProcessShipmentSerializer},
        description="Send a batch of parts out to a subcontract vendor for an outside-process "
                    "step. Creates the shipment, links the parts, and moves them to AT_OUTSIDE_PROCESS.",
    )
    @action(detail=False, methods=['post'], url_path='send_out')
    def send_out(self, request):
        step_id = request.data.get('step')
        part_ids = request.data.get('part_ids') or []
        if not step_id or not part_ids:
            return Response({'detail': 'step and part_ids are required.'},
                            status=status.HTTP_400_BAD_REQUEST)
        step = Steps.objects.filter(pk=step_id).first()
        if step is None:
            return Response({'detail': 'Step not found.'}, status=status.HTTP_400_BAD_REQUEST)
        parts = list(Parts.objects.filter(pk__in=part_ids))
        supplier = None
        if request.data.get('supplier'):
            from Tracker.models import Companies
            supplier = Companies.objects.filter(pk=request.data['supplier']).first()
        try:
            shipment = outside_process.send_parts_out(
                step=step, parts=parts, supplier=supplier,
                reference=request.data.get('reference', ''), user=request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OutsideProcessShipmentSerializer(shipment, context={'request': request}).data,
                        status=status.HTTP_201_CREATED)

    @extend_schema(
        responses=ReadyToShipGroupSerializer(many=True),
        description="Shipper board: parts staged at outside-process steps (not yet sent), "
                    "grouped by step/vendor across work orders, ready to dispatch.",
    )
    @action(detail=False, methods=['get'], url_path='ready_to_ship')
    def ready_to_ship(self, request):
        data = ReadyToShipGroupSerializer(
            outside_process.build_ready_to_ship_groups(), many=True).data
        # This action rides a paginated ModelViewSet, so the generated client types
        # the response as a paginated envelope — match it (the list is small; the
        # page params are accepted but unused).
        return Response({"count": len(data), "next": None, "previous": None, "results": data})

    @extend_schema(request=None, responses={201: QualityReportsSerializer},
                   description="Receive the shipment back and open its return inspection.")
    @action(detail=True, methods=['post'], url_path='receive_back')
    def receive_back(self, request, pk=None):
        shipment = self.get_object()
        try:
            report = outside_process.receive_parts_back(shipment, request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return self._qr_response(report, status.HTTP_201_CREATED)

    @extend_schema(responses={200: SamplePlanResponseSerializer},
                   description="Acceptance-sampling plan for the returned batch (lot size = returned count).")
    @action(detail=True, methods=['get'], url_path='sample_plan')
    def sample_plan(self, request, pk=None):
        shipment = self.get_object()
        try:
            sp = outside_process.sample_plan_for_shipment(shipment)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        step = shipment.step
        chars = [
            {'id': m.id, 'label': m.label, 'unit': m.unit or '', 'type': m.type,
             'nominal': float(m.nominal) if m.nominal is not None else None,
             'upper_tol': float(m.upper_tol) if m.upper_tol is not None else None,
             'lower_tol': float(m.lower_tol) if m.lower_tol is not None else None}
            for m in (step.required_measurements.all() if step else [])
        ]
        rs = outside_process.resolve_sampling_ruleset(step, shipment.supplier) if step else None
        ex = outside_process._return_execution(shipment)
        return Response(SamplePlanResponseSerializer({
            **sp.__dict__,
            'variables_characteristic_id': rs.variables_characteristic_id if rs else None,
            'characteristics': chars,
            'step_id': step.id if step else None,
            'has_substeps': bool(step and step.substeps.filter(archived=False).exists()),
            'step_execution_id': ex.id if ex else None,
        }).data)

    @extend_schema(request=None, responses={200: QualityReportsSerializer})
    @action(detail=True, methods=['post'])
    def accept(self, request, pk=None):
        shipment = self.get_object()
        report = self._return_report(shipment)
        if report is None:
            return Response({'detail': 'No return inspection for this shipment.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            report = outside_process.accept_return(report, request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return self._qr_response(report)

    @extend_schema(request=None, responses={200: QualityReportsSerializer})
    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        shipment = self.get_object()
        report = self._return_report(shipment)
        if report is None:
            return Response({'detail': 'No return inspection for this shipment.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            report = outside_process.reject_return(report, request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return self._qr_response(report)

    @extend_schema(request=RecordBulkRequestSerializer, responses={200: QualityReportsSerializer},
                   description="Record the return sample's defectives found, as a batch "
                               "(attribute plans) — the purchased lot's bulk tally.")
    @action(detail=True, methods=['post'], url_path='record_bulk')
    def record_bulk(self, request, pk=None):
        from Tracker.services.qms import receiving_inspection
        shipment = self.get_object()
        report = self._return_report(shipment)
        if report is None:
            return Response({'detail': 'No return inspection for this shipment.'},
                            status=status.HTTP_400_BAD_REQUEST)
        ser = RecordBulkRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            report = receiving_inspection.record_bulk(
                report, ser.validated_data['defectives_found'], request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return self._qr_response(report)

    @extend_schema(request=RecordUnitsRequestSerializer, responses={200: QualityReportsSerializer},
                   description="Record the return sample's readings unit by unit (variables "
                               "plans) — the purchased lot's per-unit grid.")
    @action(detail=True, methods=['post'], url_path='record_units')
    def record_units(self, request, pk=None):
        from Tracker.services.qms import receiving_inspection
        shipment = self.get_object()
        report = self._return_report(shipment)
        if report is None:
            return Response({'detail': 'No return inspection for this shipment.'},
                            status=status.HTTP_400_BAD_REQUEST)
        ser = RecordUnitsRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            report = receiving_inspection.record_sample_units(
                report, ser.validated_data['units'], request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return self._qr_response(report)

    @extend_schema(
        # The purchased lot's request and response (MaterialLotViewSet.accept_incomplete):
        # one contract, one set of schema components.
        request=AcceptIncompleteRequestSerializer,
        responses={200: AcceptIncompleteResponseSerializer},
        description="Accept a return whose inspection sample isn't finished, on a reason — "
                    "the purchased lot's route. A holder of accept_incomplete_sample "
                    "approves their own (ACCEPTED); anyone else's waits (REQUESTED). The "
                    "report keeps no verdict.",
    )
    @action(detail=True, methods=['post'], url_path='accept-incomplete')
    def accept_incomplete(self, request, pk=None):
        from Tracker.services.qms import receiving_inspection
        shipment = self.get_object()
        report = self._return_report(shipment)
        if report is None:
            return Response({'detail': 'No return inspection for this shipment.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            outcome, approval = receiving_inspection.request_accept_incomplete(
                report, request.user, request.data.get('reason', ''))
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'outcome': outcome, 'approval_number': approval.approval_number})
