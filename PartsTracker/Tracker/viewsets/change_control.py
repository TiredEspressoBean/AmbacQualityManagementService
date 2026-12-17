"""
Viewsets for Change Control artifacts (PCR / PCO / PCN).

Lifecycle transitions are exposed as @action endpoints (POST). Direct
PUT/PATCH is limited to fields safe to edit while the artifact is in
its initial DRAFT state — state machine transitions go through the
service layer via the action endpoints.

Mode resolution:
- The tenant's `change_control_mode` setting determines whether we
  pass SIMPLIFIED or REGULATED to lifecycle services.
- Until the Tenant model gains the field (separate work item), we
  default to SIMPLIFIED. Override by setting `_change_control_mode`
  on the request via middleware or by including a `mode` query param
  for testing.
"""
from __future__ import annotations

from drf_spectacular.utils import extend_schema, inline_serializer
from drf_spectacular.types import OpenApiTypes
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from Tracker.models import (
    ProcessChangeNotice,
    ProcessChangeOrder,
    ProcessChangeRequest,
)
from Tracker.serializers.change_control import (
    PcnClosePayloadSerializer,
    PcoAuthorPayloadSerializer,
    PcoCancelPayloadSerializer,
    PcoImplementPayloadSerializer,
    PcrCancelPayloadSerializer,
    PcrRejectPayloadSerializer,
    ProcessChangeNoticeSerializer,
    ProcessChangeOrderSerializer,
    ProcessChangeRequestSerializer,
)
from Tracker.services.change_control import (
    ChangeControlMode,
    approve_pcr,
    approve_pco,
    author_pco,
    cancel_pco,
    cancel_pcr,
    close_pcn,
    implement_pco,
    mark_pco_approved,
    next_artifact_number,
    reject_pcr,
    release_pcn,
    submit_pcr,
)
from Tracker.viewsets.base import TenantScopedMixin


def _resolve_mode(request) -> str:
    """Pick SIMPLIFIED vs REGULATED for lifecycle services.

    Reads `Tenant.change_control_mode` via the shared resolver so the
    viewset layer and the approval-signature cascade always agree.

    No query-param override: SIMPLIFIED auto-approves PCOs at PCR
    approval, so accepting a client-supplied mode flag would let any
    tenant user bypass the REGULATED signature workflow simply by
    appending `?mode=SIMPLIFIED` to a request.
    """
    from Tracker.services.change_control import resolve_change_control_mode
    return resolve_change_control_mode(getattr(request, 'tenant', None))


def _bad_request(message: str) -> Response:
    return Response({'detail': str(message)}, status=status.HTTP_400_BAD_REQUEST)


def _latest_approval_request_for(content_object):
    """Return the most recent `ApprovalRequest` for a content object.

    Used by REGULATED-mode gates that need to confirm signatures are
    in before allowing the finalizer endpoint to flip artifact state.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ApprovalRequest
    ct = ContentType.objects.get_for_model(type(content_object))
    # tenant-safe: SecureManager auto-scopes via TenantMiddleware.
    # Live requests only: one archived when its object was sent back for fresh
    # signatures (rebase._retire_order_approvals) no longer counts (K1).
    return (
        ApprovalRequest.objects.filter(content_type=ct, object_id=str(content_object.id),  # tenant-safe: SecureManager auto-scopes
                                       archived=False)
        .order_by('-requested_at')
        .first()
    )


# ---------------------------------------------------------------------------
# ProcessChangeRequest viewset
# ---------------------------------------------------------------------------


def _stranded(raw):
    """Stranded-part resolutions with a scrapped core's reason and destruction record
    parsed — {'category', 'destruction'}, as every core scrap takes them (user ruling
    2026-12-15)."""
    from Tracker.serializers.reman import core_scrap_input
    if not raw:
        return None
    return {pid: ({**r, **core_scrap_input(r)} if isinstance(r, dict) else r)
            for pid, r in raw.items()}

class ProcessChangeRequestViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD + lifecycle actions for ProcessChangeRequest.

    Lifecycle endpoints:
        POST /api/process-change-requests/{id}/submit/
        POST /api/process-change-requests/{id}/approve/
        POST /api/process-change-requests/{id}/reject/   {reason}
        POST /api/process-change-requests/{id}/cancel/   {reason?}
    """

    queryset = ProcessChangeRequest.unscoped.all().select_related(
        'target_process', 'created_by', 'submitted_by',
    )
    serializer_class = ProcessChangeRequestSerializer
    filterset_fields = ['status', 'target_process', 'draft_process_version', 'priority']
    ordering_fields = ['created_at', 'updated_at', 'priority']
    ordering = ['-created_at']

    # Custom action perms — TenantModelPermissions only maps default CRUD
    # methods. `propose` forks a DRAFT Process AND creates a PCR row, so
    # require both perms. `approve`/`reject` additionally require
    # change_processes (an authoring perm): in SIMPLIFIED mode approval
    # auto-creates an auto-approved PCO — i.e. it changes the live process —
    # so it must not be reachable on change_processchangerequest alone,
    # which every doer role holds for raising/editing requests.
    action_permissions = {
        'propose': ['add_processchangerequest', 'add_processes'],
        'submit': ['change_processchangerequest'],
        'approve': ['change_processchangerequest', 'change_processes'],
        'reject': ['change_processchangerequest', 'change_processes'],
        'cancel': ['change_processchangerequest'],
        # The author redoes the change on the current routing: editing the request.
        'bring_up_to_date': ['change_processchangerequest'],
        # Extending a temporary change raises a new PCR, so it is raising a request.
        'extend': ['add_processchangerequest'],
        # Moving a work order off a deviation re-points its parts, as a migration does.
        'return_to_baseline': ['change_processchangeorder'],
    }

    # State transitions on an existing PCR (change_) — skip the base POST→add_
    # CRUD gate so `action_permissions` is the sole gate. `propose` is NOT exempt:
    # it genuinely creates a PCR, so add_processchangerequest is the right gate.
    crud_exempt_actions = {'submit', 'approve', 'reject', 'cancel', 'extend',
                           'return_to_baseline', 'bring_up_to_date'}

    def update(self, request, *args, **kwargs):
        # PATCH comes through here too (partial_update -> update).
        from Tracker.services.change_control.process_change import assert_pcr_editable
        try:
            assert_pcr_editable(self.get_object(), request.data.keys())
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        """Auto-generate artifact_number on create."""
        tenant = self.tenant
        artifact_number = next_artifact_number(
            tenant_id=tenant.id,
            artifact_type='PCR',
        )
        serializer.save(
            tenant=tenant,
            artifact_number=artifact_number,
            created_by=self.request.user,
        )

    # The handler never reads request.data -- narrative fields are PATCHed
    # before this is called -- so the body is empty. Undeclared, spectacular
    # inferred ProcessChangeRequestRequest and the client demanded a full PCR.
    @extend_schema(request=None, responses={200: ProcessChangeRequestSerializer})
    @action(detail=True, methods=['post'], url_path='submit')
    def submit(self, request, pk=None):
        pcr = self.get_object()
        try:
            submit_pcr(pcr, user=request.user)
        except ValueError as exc:
            return _bad_request(exc)
        pcr.refresh_from_db()
        return Response(self.get_serializer(pcr).data)

    @extend_schema(
        request=inline_serializer(
            name="ProposeProcessChangeRequest",
            fields={
                "target_process_id": serializers.UUIDField(),
                "title": serializers.CharField(required=False, allow_blank=True),
                "proposed_change": serializers.CharField(required=False, allow_blank=True),
                "justification": serializers.CharField(required=False, allow_blank=True),
                "risk_analysis": serializers.CharField(required=False, allow_blank=True),
                "priority": serializers.CharField(required=False),
                "customer_notification_required": serializers.BooleanField(required=False),
            },
        ),
        responses={
            201: inline_serializer(
                name="ProposeProcessChangeResponse",
                fields={
                    "pcr_id": serializers.UUIDField(),
                    "draft_process_id": serializers.UUIDField(),
                    "artifact_number": serializers.CharField(),
                },
            ),
            400: {"description": "Target process is not in APPROVED status - only approved processes can be forked into a PCR draft."},
        },
        description=(
            "Start a PCR by forking a DRAFT process version up-front. "
            "The engineer is then redirected to the DRAFT's editor; they "
            "make node-level edits and submit the PCR with the diff "
            "attached. Replaces the legacy text-only PCR-first flow."
        ),
        tags=["Change Control"],
    )
    @action(detail=False, methods=["post"], url_path="propose")
    def propose(self, request):
        """Engineer entry point — fork a DRAFT and create a linked PCR row.

        Multiple open PCRs against the same target_process are allowed —
        one whose routing moved on is refused at approval until its author
        brings it up to date (see `services/change_control/rebase.py`).
        """
        from Tracker.services.change_control.process_change import propose_process_change
        from Tracker.models import Processes

        target_id = request.data.get("target_process_id")
        if not target_id:
            return _bad_request(ValueError("target_process_id is required."))

        try:
            # tenant-safe: SecureManager auto-scopes via TenantMiddleware
            # ContextVar; explicit cross-tenant check follows below.
            target = Processes.objects.get(id=target_id)
        except Processes.DoesNotExist:
            return Response({"detail": "Target process not found."}, status=status.HTTP_404_NOT_FOUND)

        # Defense in depth: SecureManager already scopes by tenant, but
        # assert explicitly so an SecureManager fallback (e.g. superuser
        # bypass) can't end up forking a foreign tenant's process.
        if target.tenant_id != self.tenant.id:
            raise PermissionDenied("Target process belongs to a different tenant.")

        try:
            pcr, draft = propose_process_change(
                target,
                user=request.user,
                title=request.data.get("title") or "",
                proposed_change=request.data.get("proposed_change") or "",
                justification=request.data.get("justification") or "",
                risk_analysis=request.data.get("risk_analysis") or "",
                priority=request.data.get("priority") or "NORMAL",
                customer_notification_required=bool(
                    request.data.get("customer_notification_required", False)
                ),
            )
        except ValueError as exc:
            return _bad_request(exc)

        return Response(
            {
                "pcr_id": str(pcr.id),
                "draft_process_id": str(draft.id),
                "artifact_number": pcr.artifact_number,
            },
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        request=None,
        responses={200: inline_serializer(
            name='PcrApproveResponse',
            fields={
                'pcr': ProcessChangeRequestSerializer(),
                'pco': ProcessChangeOrderSerializer(),
            },
        ), 400: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        from Tracker.services.change_control.process_change import PcrOutOfDate
        from Tracker.services.change_control.process_change import ChangeControlMode
        pcr = self.get_object()
        mode = _resolve_mode(request)

        # REGULATED mode: this endpoint is a finalizer, not an override.
        # The PCR's ApprovalRequest must already be APPROVED by collected
        # signatures. In practice the auto-cascade in
        # `apply_approval_decision_to_content_object` fires
        # `approve_pcr` as soon as the AR transitions to APPROVED, so by
        # the time clients call this they typically find PCR.status
        # already APPROVED. Treat that as idempotent confirm rather than
        # a hard 400 — return the existing PCO so the client can keep
        # one code path for "approve & fetch result" in both modes.
        if mode == ChangeControlMode.REGULATED:
            ar = _latest_approval_request_for(pcr)
            if ar is None:
                return Response(
                    {'detail': 'No approval request exists for this PCR. Submit it first.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if ar.status != 'APPROVED':
                return Response(
                    {
                        'detail': (
                            'Approval signatures are still pending. '
                            'Wait for all required approvers to respond.'
                        ),
                        'approval_request_id': str(ar.id),
                        'approval_request_status': ar.status,
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        if pcr.status == ProcessChangeRequest.Status.APPROVED:
            existing_pco = getattr(pcr, 'order', None)
            if existing_pco is not None:
                return Response({
                    'pcr': self.get_serializer(pcr).data,
                    'pco': ProcessChangeOrderSerializer(
                        existing_pco, context=self.get_serializer_context(),
                    ).data,
                    'idempotent': True,
                })

        try:
            pco = approve_pcr(pcr, user=request.user, mode=mode)
        except PcrOutOfDate as exc:
            # Before ValueError: it is one. The routing moved on since this was
            # proposed; the author brings it up to date (user ruling 2026-12-09).
            return Response({'detail': str(exc), 'code': 'out_of_date'},
                            status=status.HTTP_409_CONFLICT)
        except ValueError as exc:
            return _bad_request(exc)
        return Response({
            'pcr': self.get_serializer(pcr).data,
            'pco': ProcessChangeOrderSerializer(pco, context=self.get_serializer_context()).data,
        })

    @extend_schema(
        request=PcrRejectPayloadSerializer,
        responses={200: ProcessChangeRequestSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        pcr = self.get_object()
        payload = PcrRejectPayloadSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            reject_pcr(pcr, user=request.user, reason=payload.validated_data['reason'])
        except ValueError as exc:
            return _bad_request(exc)
        pcr.refresh_from_db()
        return Response(self.get_serializer(pcr).data)

    @extend_schema(
        request=None,
        responses={200: ProcessChangeRequestSerializer, 400: OpenApiTypes.OBJECT},
        description=("Re-anchor the change on the current approved routing: a fresh draft "
                     "from it, the earlier proposal kept in previous_change_diff for the "
                     "author to re-make, and the change sent for approval again."),
    )
    @action(detail=True, methods=['post'], url_path='bring_up_to_date')
    def bring_up_to_date(self, request, pk=None):
        from Tracker.services.change_control.rebase import bring_pcr_up_to_date
        pcr = self.get_object()
        try:
            bring_pcr_up_to_date(pcr, user=request.user)
        except ValueError as exc:
            return _bad_request(exc)
        pcr.refresh_from_db()
        return Response(self.get_serializer(pcr).data)

    @extend_schema(
        request=PcrCancelPayloadSerializer,
        responses={200: ProcessChangeRequestSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        pcr = self.get_object()
        payload = PcrCancelPayloadSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            cancel_pcr(
                pcr,
                user=request.user,
                reason=payload.validated_data.get('reason', ''),
            )
        except ValueError as exc:
            return _bad_request(exc)
        pcr.refresh_from_db()
        return Response(self.get_serializer(pcr).data)

    @extend_schema(
        request=inline_serializer(name='PcrExtendInput', fields={
            'temporary_until': serializers.DateField(),
            'justification': serializers.CharField(required=False, allow_blank=True),
        }),
        responses={201: ProcessChangeRequestSerializer, 400: OpenApiTypes.OBJECT},
        description="Raise the PCR that extends this temporary change to a new end date. "
                    "It is a DRAFT; submit and approve it like any other change.",
    )
    @action(detail=True, methods=['post'], url_path='extend')
    def extend(self, request, pk=None):
        from Tracker.services.change_control.process_change import propose_temporary_extension
        temporary = self.get_object()
        field = serializers.DateField()
        try:
            until = field.to_internal_value(request.data.get('temporary_until'))
        except serializers.ValidationError:
            return Response({'detail': 'temporary_until must be a date.'}, status=400)
        try:
            extension = propose_temporary_extension(
                temporary, user=request.user, temporary_until=until,
                justification=request.data.get('justification', '') or '')
        except ValueError as exc:
            return _bad_request(exc)
        return Response(self.get_serializer(extension).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=inline_serializer(name='PcrReturnToBaselineInput', fields={
            'work_order': serializers.UUIDField(),
            'stranded_resolutions': serializers.DictField(required=False),
        }),
        responses={200: OpenApiTypes.OBJECT, 400: OpenApiTypes.OBJECT},
        description="Move one of this temporary change's work orders back to the baseline, "
                    "re-pointing its parts by step identity. A part at a step the baseline "
                    "lacks needs a resolution (the same shape as PCO implementation).",
    )
    @action(detail=True, methods=['post'], url_path='return-to-baseline')
    def return_to_baseline(self, request, pk=None):
        from Tracker.models import WorkOrder
        from Tracker.services.change_control.part_remap import StrandedPartsNeedResolution
        from Tracker.services.change_control.temporary import (
            return_to_baseline, temporary_versions_of)
        pcr = self.get_object()
        versions = temporary_versions_of(pcr)
        if not versions:
            return Response({'detail': f"{pcr.artifact_number} isn't a temporary change in force."},
                            status=400)
        wo = WorkOrder.objects.filter(pk=request.data.get('work_order'),  # tenant-safe: .objects auto-scopes
                                      process__in=versions).first()
        if wo is None:
            return Response({'detail': "That work order isn't on this temporary change."},
                            status=400)
        try:
            return_to_baseline(wo, resolutions=_stranded(request.data.get('stranded_resolutions')),
                               user=request.user)
        except StrandedPartsNeedResolution as exc:
            return Response({'detail': str(exc), 'stranded': exc.stranded}, status=400)
        except ValueError as exc:
            return _bad_request(exc)
        return Response({'work_order': str(wo.id), 'process': str(wo.process_id),
                         'process_version': wo.process.version})


# ---------------------------------------------------------------------------
# ProcessChangeOrder viewset
# ---------------------------------------------------------------------------

class ProcessChangeOrderViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD + lifecycle actions for ProcessChangeOrder.

    POs are created indirectly via PCR approval — the POST endpoint
    is disallowed; PCO comes into existence as a side-effect of
    approving its parent PCR.

    Lifecycle endpoints:
        POST /api/process-change-orders/{id}/author/    {implementation_plan?, effective_date?}
        POST /api/process-change-orders/{id}/approve/   (REGULATED — creates ApprovalRequest)
        POST /api/process-change-orders/{id}/mark-approved/  (used post-signature collection)
        POST /api/process-change-orders/{id}/implement/ {migration_disposition, ...}
        POST /api/process-change-orders/{id}/cancel/    {reason?}
        POST /api/process-change-orders/{id}/new-version/  {temporary_until, reason?}
    """

    queryset = ProcessChangeOrder.unscoped.all().select_related(
        'request',
        'request__target_process',
        'draft_process_version',
        'approved_by',
        'implemented_by',
    )
    serializer_class = ProcessChangeOrderSerializer
    filterset_fields = ['status', 'request', 'migration_disposition']
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-created_at']

    action_permissions = {
        'author': ['change_processchangeorder'],
        'approve': ['change_processchangeorder'],
        'mark_approved': ['change_processchangeorder'],
        'implement': ['change_processchangeorder'],
        'cancel': ['change_processchangeorder'],
        # Ends this order and raises a new version of its request: both halves.
        'new_version': ['change_processchangeorder', 'add_processchangerequest'],
        'affected_workorders': ['view_processchangeorder'],
    }

    # These are POST state-transitions on an *existing* PCO (a change_), not
    # object creation — so skip the base POST→add_processchangeorder CRUD gate and
    # let the declared `action_permissions` (change_processchangeorder) be the sole
    # gate. Without this, a user with change_ but not add_ sees the lifecycle
    # buttons (FE gates on change_) yet gets a 403 from the action.
    crud_exempt_actions = {'author', 'approve', 'mark_approved', 'implement', 'cancel',
                           'new_version'}

    # PCOs are created indirectly via PCR approval. POST/PUT/DELETE on
    # the collection or individual rows are blocked; only PATCH (limited
    # field set) and the @action lifecycle endpoints are allowed.
    def create(self, request, *args, **kwargs):
        return Response(
            {"detail": "PCOs are created by approving a PCR, not via direct POST."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def update(self, request, *args, **kwargs):
        return Response(
            {"detail": "Full replace via PUT is not allowed; use PATCH or @action lifecycle endpoints."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def destroy(self, request, *args, **kwargs):
        return Response(
            {"detail": "PCOs cannot be deleted; cancel them via the cancel action instead."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    @extend_schema(
        request=PcoAuthorPayloadSerializer,
        responses={200: ProcessChangeOrderSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='author')
    def author(self, request, pk=None):
        pco = self.get_object()
        payload = PcoAuthorPayloadSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            author_pco(
                pco,
                user=request.user,
                implementation_plan=payload.validated_data.get('implementation_plan'),
                effective_date=payload.validated_data.get('effective_date'),
            )
        except ValueError as exc:
            return _bad_request(exc)
        pco.refresh_from_db()
        return Response(self.get_serializer(pco).data)

    @extend_schema(
        request=None,
        responses={200: inline_serializer(
            name='PcoApproveResponse',
            fields={
                'pco': ProcessChangeOrderSerializer(),
                'approval_request_id': serializers.CharField(),
            },
        ), 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        """Submit PCO for approval (REGULATED mode — creates an
        ApprovalRequest). Once signatures are collected, call
        `mark-approved` to flip the PCO state."""
        pco = self.get_object()
        try:
            approval_request = approve_pco(pco, user=request.user)
        except ValueError as exc:
            return _bad_request(exc)
        return Response({
            'pco': self.get_serializer(pco).data,
            'approval_request_id': str(approval_request.id),
        })

    @extend_schema(
        request=None,
        responses={200: ProcessChangeOrderSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='mark-approved')
    def mark_approved(self, request, pk=None):
        """Finalize PCO approval after signatures are collected.
        Enforces separation of duties (approver != PCO author)."""
        pco = self.get_object()

        # REGULATED mode: signatures are the gate, this endpoint only
        # finalizes. Without this check, a user could skip `approve`
        # (which creates the ApprovalRequest) and flip the PCO state
        # directly — bypassing signature collection entirely. Mirrors
        # the PCR `/approve/` gate.
        if _resolve_mode(request) == ChangeControlMode.REGULATED:
            ar = _latest_approval_request_for(pco)
            if ar is None:
                return Response(
                    {'detail': 'No approval request exists for this PCO. Submit it via /approve/ first.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if ar.status != 'APPROVED':
                return Response(
                    {
                        'detail': (
                            'Approval signatures are still pending. '
                            'Wait for all required approvers to respond.'
                        ),
                        'approval_request_id': str(ar.id),
                        'approval_request_status': ar.status,
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        try:
            mark_pco_approved(pco, user=request.user,
                              approval_request=_latest_approval_request_for(pco)
                              if _resolve_mode(request) == ChangeControlMode.REGULATED else None)
        except ValueError as exc:
            return _bad_request(exc)
        pco.refresh_from_db()
        return Response(self.get_serializer(pco).data)

    # Shape comes from impact_analysis.affected_workorders_with_impact plus
    # part_remap._stranded_info. portable_count/stranded are only emitted when
    # the PCO has a draft process version to classify against, so they are
    # optional; everything else is always present.
    @extend_schema(
        responses={200: inline_serializer(
            name='AffectedWorkordersResponse',
            fields={
                'results': serializers.ListField(child=inline_serializer(
                    name='AffectedWorkorderRow',
                    fields={
                        'wo_id': serializers.UUIDField(),
                        'erp_id': serializers.CharField(),
                        'status': serializers.CharField(),
                        'priority': serializers.IntegerField(),
                        'quantity': serializers.IntegerField(),
                        'total_parts': serializers.IntegerField(),
                        'affected_parts': serializers.IntegerField(),
                        'portable_count': serializers.IntegerField(required=False),
                        # Temporary changes only: which chain version the WO is on,
                        # and whether the deviation applies to it cleanly.
                        'version': serializers.IntegerField(required=False),
                        'version_id': serializers.UUIDField(required=False),
                        'applies_cleanly': serializers.BooleanField(required=False),
                        'not_clean_reason': serializers.CharField(required=False, allow_null=True),
                        'stranded': serializers.ListField(
                            required=False,
                            child=inline_serializer(
                                name='StrandedPart',
                                fields={
                                    'part_id': serializers.UUIDField(),
                                    'wo_id': serializers.UUIDField(),
                                    'step_id': serializers.UUIDField(),
                                    'step_name': serializers.CharField(),
                                    'is_core': serializers.BooleanField(),
                                    'core_destroy_required': serializers.BooleanField(),
                                },
                            ),
                        ),
                    },
                )),
                'available_steps': serializers.ListField(child=inline_serializer(
                    name='AvailableStep',
                    fields={
                        'id': serializers.UUIDField(),
                        'name': serializers.CharField(),
                    },
                )),
            },
        )}
    )
    @action(detail=True, methods=['get'], url_path='affected-workorders')
    def affected_workorders(self, request, pk=None):
        """Per-WO impact summary for the PCO migration picker.

        Returns a list of in-flight WOs with metadata (status, priority,
        total in-flight parts, parts whose current step is touched by
        the PCR diff). Drives the `MIGRATE_SELECTED` picker.
        """
        from Tracker.services.change_control.impact_analysis import (
            affected_workorders_with_impact,
        )
        pco = self.get_object()
        diff = getattr(pco.request, 'proposed_change_diff', None) or {}
        if pco.request.is_temporary and pco.draft_process_version is not None:
            # A deviation reaches in-flight work on every approved version of the chain.
            from Tracker.services.change_control.temporary import reach_rows
            rows = reach_rows(pco.request, pco.draft_process_version)
        else:
            rows = affected_workorders_with_impact(
                target_process=pco.request.target_process,
                proposed_change_diff=diff,
                new_process=pco.draft_process_version,
            )
        # Surviving steps in the new version — the RELOCATE targets the picker
        # offers for parts stranded at a removed step.
        draft = pco.draft_process_version
        available_steps = (
            [{'id': str(ps.step_id), 'name': ps.step.name}
             for ps in draft.process_steps.select_related('step').all()]
            if draft else []
        )
        return Response({'results': rows, 'available_steps': available_steps})

    @extend_schema(
        request=PcoImplementPayloadSerializer,
        responses={200: inline_serializer(
            name='PcoImplementResponse',
            fields={
                'pco': ProcessChangeOrderSerializer(),
                'pcn': ProcessChangeNoticeSerializer(),
            },
        ), 400: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='implement')
    def implement(self, request, pk=None):
        pco = self.get_object()
        payload = PcoImplementPayloadSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        mode = _resolve_mode(request)
        from Tracker.services.change_control.part_remap import StrandedPartsNeedResolution
        from Tracker.services.change_control.process_change import PcrOutOfDate
        try:
            pcn = implement_pco(
                pco,
                user=request.user,
                migration_disposition=payload.validated_data['migration_disposition'],
                migration_reason=payload.validated_data.get('migration_reason', ''),
                selected_workorder_ids=payload.validated_data.get('selected_workorder_ids') or None,
                stranded_resolutions=_stranded(payload.validated_data.get('stranded_resolutions')),
                mode=mode,
            )
        except StrandedPartsNeedResolution as exc:
            # 400 with the stranded list so the picker can prompt for resolutions.
            return Response({'detail': str(exc), 'stranded': exc.stranded}, status=400)
        except PcrOutOfDate as exc:
            # The routing moved on since this was approved (user ruling 2026-12-09).
            return Response({'detail': str(exc), 'code': 'out_of_date'},
                            status=status.HTTP_409_CONFLICT)
        except ValueError as exc:
            return _bad_request(exc)
        pco.refresh_from_db()
        return Response({
            'pco': self.get_serializer(pco).data,
            'pcn': ProcessChangeNoticeSerializer(pcn, context=self.get_serializer_context()).data,
        })

    @extend_schema(
        request=PcoCancelPayloadSerializer,
        responses={200: ProcessChangeOrderSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        pco = self.get_object()
        payload = PcoCancelPayloadSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            cancel_pco(
                pco,
                user=request.user,
                reason=payload.validated_data.get('reason', ''),
            )
        except ValueError as exc:
            return _bad_request(exc)
        pco.refresh_from_db()
        return Response(self.get_serializer(pco).data)

    @extend_schema(
        request=inline_serializer(name='PcoNewVersionInput', fields={
            'temporary_until': serializers.DateField(),
            'reason': serializers.CharField(required=False, allow_blank=True),
        }),
        responses={201: ProcessChangeRequestSerializer, 400: OpenApiTypes.OBJECT},
        description="A temporary change whose end date passed before it was implemented: "
                    "end this order and make a new version of its change request with a new "
                    "end date. The new version is a DRAFT; submit and approve it again.",
    )
    @action(detail=True, methods=['post'], url_path='new-version')
    def new_version(self, request, pk=None):
        from Tracker.services.change_control.temporary import new_version_with_end_date
        pco = self.get_object()
        try:
            until = serializers.DateField().to_internal_value(request.data.get('temporary_until'))
        except serializers.ValidationError:
            return Response({'detail': 'temporary_until must be a date.'}, status=400)
        try:
            new = new_version_with_end_date(pco.request, user=request.user, temporary_until=until,
                                            reason=request.data.get('reason', '') or '')
        except ValueError as exc:
            return _bad_request(exc)
        return Response(ProcessChangeRequestSerializer(new, context=self.get_serializer_context()).data,
                        status=status.HTTP_201_CREATED)


# ---------------------------------------------------------------------------
# ProcessChangeNotice viewset
# ---------------------------------------------------------------------------

class ProcessChangeNoticeViewSet(TenantScopedMixin, viewsets.ModelViewSet):
    """CRUD + lifecycle actions for ProcessChangeNotice.

    PCNs are created indirectly via PCO implementation — direct POST
    is disallowed. Lifecycle endpoints:

        POST /api/process-change-notices/{id}/release/  (REGULATED)
        POST /api/process-change-notices/{id}/close/    {closure_evidence}
    """

    queryset = ProcessChangeNotice.unscoped.all().select_related(
        'order',
        'order__request',
        'order__request__target_process',
        'released_by',
        'closed_by',
    )
    serializer_class = ProcessChangeNoticeSerializer
    filterset_fields = ['status', 'order']
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-created_at']

    action_permissions = {
        'release': ['change_processchangenotice'],
        'close': ['change_processchangenotice'],
    }

    # Both are POST state-transitions on an existing PCN (change_), not creation —
    # skip the base POST→add_ CRUD gate; `action_permissions` is the sole gate.
    crud_exempt_actions = {'release', 'close'}

    def create(self, request, *args, **kwargs):
        return Response(
            {"detail": "PCNs are created by implementing a PCO, not via direct POST."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def update(self, request, *args, **kwargs):
        return Response(
            {"detail": "Full replace via PUT is not allowed; use PATCH or @action lifecycle endpoints."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def destroy(self, request, *args, **kwargs):
        return Response(
            {"detail": "PCNs cannot be deleted; the artifact is part of the change-control audit trail."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    @extend_schema(
        request=None,
        responses={200: ProcessChangeNoticeSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='release')
    def release(self, request, pk=None):
        pcn = self.get_object()
        try:
            release_pcn(pcn, user=request.user)
        except ValueError as exc:
            return _bad_request(exc)
        pcn.refresh_from_db()
        return Response(self.get_serializer(pcn).data)

    @extend_schema(
        request=PcnClosePayloadSerializer,
        responses={200: ProcessChangeNoticeSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='close')
    def close(self, request, pk=None):
        pcn = self.get_object()
        payload = PcnClosePayloadSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            close_pcn(
                pcn,
                user=request.user,
                closure_evidence=payload.validated_data['closure_evidence'],
            )
        except ValueError as exc:
            return _bad_request(exc)
        pcn.refresh_from_db()
        return Response(self.get_serializer(pcn).data)
