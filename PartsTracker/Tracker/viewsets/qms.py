# viewsets/qms.py - QMS ViewSets (Quality, Sampling, CAPA, 3D Models, Heatmap Annotations)
from django.db import models
from django.utils import timezone
import django_filters
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, inline_serializer, extend_schema_view, OpenApiParameter, OpenApiTypes
from rest_framework import viewsets, status, filters, serializers, mixins
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import LimitOffsetPagination

from Tracker.permissions import TenantAccessPermission
from rest_framework import parsers
from rest_framework.response import Response
from rest_framework.filters import OrderingFilter
from Tracker.filters import QuarantineDispositionFilter

from Tracker.models import (
    # QMS models
    QualityReports, QualityErrorsList, QuarantineDisposition, NCR, SupplierQualification,
    PartApproval,
    CAPA, CapaTasks, RcaRecord, CapaVerification, CapaStatus, CapaTaskStatus,
    FiveWhys, Fishbone,
    ThreeDModel, HeatMapAnnotations,
    # MES models
    SamplingRuleSet, SamplingRule, SamplingSeverityState, MeasurementDefinition,
    # Core models
    NotificationTask,
)
from Tracker.serializers.qms import (
    QualityReportsSerializer, QualityErrorsListSerializer, QuarantineDispositionSerializer,
    SupplierQualificationSerializer, QualificationStatusSerializer,
    PartApprovalSerializer, PartApprovalStatusSerializer,
    SamplingRuleSetSerializer, SamplingRuleSerializer, SamplingSeverityStateSerializer,
    MeasurementDefinitionSerializer,
    CAPASerializer, CapaTasksSerializer, RcaRecordSerializer, CapaVerificationSerializer,
    FiveWhysSerializer, FishboneSerializer,
    FPIRecordSerializer, CapaDecisionRequestSerializer,
    NCRSerializer, RaiseNCRSerializer, AddPartsToNCRSerializer, CombineNCRsSerializer, AssignNCRSerializer, AddDefectsToNCRSerializer, CorrectContainmentSerializer,
)
from Tracker.serializers.dms import ThreeDModelSerializer, HeatMapAnnotationsSerializer
from Tracker.serializers.reman import core_scrap_fields
# Module-level so `request_approval` can name it in @extend_schema; the
# function-local import stays for the runtime path.
from Tracker.serializers.core import ApprovalRequestSerializer
from Tracker.serializers.csv_import import create_import_serializer_for_model
from .core import ListMetadataMixin
from .mixins import CSVImportMixin, DataExportMixin, VersionHistoryMixin
from .base import TenantScopedMixin
from Tracker.services.core.clock import tenant_today
from .mixins import SecondPersonMixin


# ===== QUALITY VIEWSETS =====

class QualityReportViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    queryset = QualityReports.unscoped.all()
    serializer_class = QualityReportsSerializer
    pagination_class = LimitOffsetPagination
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    # batch_execution reaches batch-scope inspection reports (part is null on
    # those); batch_execution__parts is the traveler read pattern — "the batch
    # reports for this part" via the batch's member-parts M2M.
    filterset_fields = {
        'status': ['exact'], 'part': ['exact'], 'step': ['exact'], 'part__work_order': ['exact'],
        'batch_execution': ['exact'], 'batch_execution__parts': ['exact'],
        # The NCR's CAPA decision: ncr__capa_decision__isnull=true + status=FAIL are
        # failures whose NCR nobody has decided on.
        'ncr': ['exact'], 'ncr__capa_decision': ['exact', 'isnull'],
    }
    ordering_fields = ['id', 'status', 'created_at']
    ordering = ['-created_at']
    search_fields = ['description', 'part__ERP_id']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return QualityReports.objects.none()

        # Apply tenant scoping first, then user filtering with optimized joins
        qs = super().get_queryset()
        return qs.select_related(
            'part', 'part__part_type', 'part__work_order', 'part__work_order__process',
            'step', 'step__part_type',
            'file', 'detected_by', 'verified_by', 'ncr', 'ncr__capa_decided_by', 'material_lot',
        ).prefetch_related(
            'operators', 'errors', 'equipment_links__equipment__equipment_type', 'personnel_links__user',
            # Each measurement names its definition and who took it: two queries a
            # measurement without these (slow-page review 2026-12-02).
            'measurements__definition', 'measurements__created_by',
        )


class ErrorTypeViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                       viewsets.ModelViewSet):
    queryset = QualityErrorsList.unscoped.all()
    serializer_class = QualityErrorsListSerializer
    # A defect-catalog entry is its name within its part type; a blank part type is a
    # general entry and matches only the general entry of that name (`part_type?`).
    # Edits version the way the API's do (QualityErrorsListSerializer.update).
    csv_import_serializer = create_import_serializer_for_model(
        QualityErrorsList, lookup_fields=['id', ('error_name', 'part_type?')])
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_fields = ["error_name", "part_type"]
    ordering_fields = ["id", "error_name", "part_type__name"]
    ordering = ["error_name"]
    search_fields = ["error_name", "part_type__name"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return QualityErrorsList.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs


def _resolve_disposition_signer(view, request):
    """Who is authorizing a disposition decision — the caller, or a cosigner?

    Returns ``(signer, error_response)``; exactly one is non-None. Mirrors
    ``FPIRecordViewSet._resolve_signer``: the caller authorizes directly when
    they hold ``approve_disposition`` (e.g. a QA Manager working the
    Dispositions surface); otherwise an authorized colleague authenticates
    inline with ``cosign_email`` / ``cosign_password`` (the standard
    second-person path — the person at the keyboard need not hold the perm).
    The returned signer is attributed as ``decision_authorized_by``.
    """
    if request.user.has_tenant_perm('approve_disposition'):
        return request.user, None

    cosigner, err = view.verify_second_person(
        request,
        permission='approve_disposition',
        throttle_prefix='disposition_decide_fail',
        code_prefix='cosign',
        email_field='cosign_email',
        password_field='cosign_password',
        messages={
            'auth_failed': 'Disposition authorization failed - check the email and password.',
            'self': 'The person authorizing the disposition must be different from the '
                    'person logged in.',
            'not_permitted': 'That user is not authorized to approve disposition decisions.',
        },
    )
    if err is not None:
        return None, view.second_person_error_response(err)
    if cosigner is None:
        return None, Response(
            {'detail': 'A disposition decision must be authorized. Ask someone with '
                       'disposition-approval authority to co-sign.',
             'code': 'cosign_required'},
            status=status.HTTP_403_FORBIDDEN)
    return cosigner, None


_DECIDE_PROPERTIES = {
    "disposition_type": {"type": "string", "enum": [c[0] for c in QuarantineDisposition.DISPOSITION_TYPES]},
    "notes": {"type": "string", "description": "Optional decision rationale"},
    "customer_approval_reference": {"type": "string", "description": "Required for USE_AS_IS / REPAIR — the concession/deviation reference"},
    "customer_approval_date": {"type": "string", "format": "date", "description": "Optional approval date (defaults to today)"},
    "cosign_email": {"type": "string", "description": "Email of an authorized approver co-signing (when the caller lacks approve_disposition)"},
    "cosign_password": {"type": "string", "description": "That person's password. Verified inline; they are never logged in, and the decision is attributed to them."},
    # Scrapping a core whose order requires units not returned to be destroyed records how
    # (user ruling 2026-12-15) — the fields the core's own Scrap takes.
    "destruction_method": {"type": "string", "enum": ["CRUSHED", "CUT", "DRILLED", "OTHER"]},
    "destroyed_on": {"type": "string", "format": "date"},
    "destruction_witness": {"type": "string"},
}


def _destruction(request):
    """The destruction record a SCRAP decision carries for a core on a destroy order."""
    from Tracker.serializers.reman import core_scrap_input
    return core_scrap_input(request.data)['destruction']


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter(
    name='awaiting_decision', type=bool, required=False,
    description="Only NCRs with a disposition still waiting on a decision (open, undecided) — "
                "the dashboard's \"Awaiting disposition decision\" count.")]))
class NCRViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, SecondPersonMixin,
                 mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                 mixins.UpdateModelMixin, viewsets.GenericViewSet):
    """NCRs — the nonconformance, apart from the decisions under it.

    Create raises one over parts a person picks (services/qms/ncr.raise_ncr_for_parts);
    the product raises the rest from failed inspections. PATCH edits the header
    (description, severity, containment). Its decisions are made per part through
    `decide` (all still waiting, or the parts named), co-signable as a disposition's is.
    Not deleted: an NCR is closed by its decisions.
    """
    queryset = NCR.unscoped.all()
    serializer_class = NCRSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_fields = {
        'state': ['exact'], 'severity': ['exact'], 'step': ['exact'], 'work_order': ['exact'],
        'batch_execution': ['exact'], 'capa_decision': ['exact', 'isnull'],
        # A part's failed loads: its page names the NCR even when the part had left the
        # step (no decision of its own) — walk 2026-11-30.
        'batch_execution__parts': ['exact'],
        'dispositions__part': ['exact'],
        # A combined NCR's CAPA call is the one it was combined into: "awaiting a CAPA
        # decision" asks combined_into__isnull=true as well.
        'combined_into': ['isnull'],
        'assigned_to': ['exact', 'isnull'],
        # "Open longer than N days" (the dashboard's attention link).
        'created_at': ['lt'],
    }
    search_fields = ['ncr_number', 'description', 'dispositions__part__ERP_id']
    ordering_fields = ['ncr_number', 'state', 'severity', 'created_at', 'updated_at', 'closed_at']
    ordering = ['-created_at']

    # Raising one, or adding parts to it, is anyone's who can flag a problem (add_ncr);
    # its header and containment are the leads' and QA's (change_ncr, PATCH's CRUD gate)
    # — user ruling 2026-11-17.
    action_permissions = {
        'add_parts': ['add_ncr'],
        'combine': ['change_ncr'],
        'containment_complete': ['change_ncr'],
        'capa_decision': ['initiate_capa'],
        # Taking an NCR is taking its decisions — today's take (user go 2026-11-18).
        'assign': ['change_quarantinedisposition'],
        # A later finding on its records is the NCR's header work: QA and leads.
        'add_defects': ['change_ncr'],
        # Correcting recorded containment is recording it: change_ncr.
        'correct_containment': ['change_ncr'],
        'close_decided': ['close_disposition'],
    }
    crud_exempt_actions = {'decide', 'capa_decision', 'add_parts', 'containment_complete', 'combine',
                           'assign', 'close_decided', 'add_defects', 'correct_containment'}
    cosign_actions = {'decide': 'approve_disposition'}

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return NCR.objects.none()
        qs = super().get_queryset()
        if self.request.query_params.get('awaiting_decision') in ('true', 'True', '1'):
            # The dashboard count's own rule: open and undecided.
            qs = qs.filter(id__in=QuarantineDisposition.objects.open().undecided()
                           .filter(ncr__isnull=False).values('ncr_id'))
        # One query per relation for the whole page, not per NCR: members, records and
        # CAPAs are read off these (services/qms/ncr.members uses the prefetch).
        return (qs
                .select_related('step', 'work_order', 'raised_by', 'assigned_to', 'containment_completed_by',
                                'containment_corrected_by',
                                'capa_decided_by', 'batch_execution', 'combined_into')
                .prefetch_related('dispositions__part__customer_shipment__customer', 'dispositions__material_lot',
                                  'batch_execution__parts__customer_shipment__customer',
                                  'reports__part', 'reports__defects__error_type',
                                  'capas', 'combined_from', 'customer_returns')
                .distinct())

    def get_serializer_class(self):
        if self.action == 'create':
            return RaiseNCRSerializer
        return NCRSerializer

    @extend_schema(request=RaiseNCRSerializer, responses={201: NCRSerializer, 400: OpenApiTypes.OBJECT})
    def create(self, request, *args, **kwargs):
        from Tracker.services.qms.ncr import raise_ncr_for_parts
        req = RaiseNCRSerializer(data=request.data, context=self.get_serializer_context())
        req.is_valid(raise_exception=True)
        try:
            ncr = raise_ncr_for_parts(req.validated_data['parts'], user=request.user,
                                      description=req.validated_data['description'],
                                      severity=req.validated_data.get('severity') or 'MAJOR',
                                      defects=req.validated_data.get('defect_rows') or None)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(NCRSerializer(ncr, context=self.get_serializer_context()).data,
                        status=status.HTTP_201_CREATED)

    @extend_schema(
        description="Decide the NCR: every part still waiting for a decision, or the parts "
                    "named. Each part's decision is its own disposition's. Gated by "
                    "approve_disposition, co-signable. USE_AS_IS / REPAIR require a "
                    "customer/design-approval reference.",
        request={"application/json": {"type": "object", "properties": {
            **_DECIDE_PROPERTIES,
            "all": {"type": "boolean",
                    "description": "Decide everything still waiting. Required instead of parts / dispositions; "
                                   "a request with neither is refused."},
            "parts": {"type": "array", "items": {"type": "string", "format": "uuid"},
                      "description": "The parts this decision is for."},
            "dispositions": {"type": "array", "items": {"type": "string", "format": "uuid"},
                             "description": "The decisions this is for — how a rejected lot quantity, which has no part, is chosen."},
        }, "required": ["disposition_type"]}},
        responses={200: NCRSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='decide')
    def decide(self, request, pk=None):
        from Tracker.services.qms.ncr import decide_ncr
        ncr = self.get_object()
        disposition_type = request.data.get('disposition_type')
        if not disposition_type:
            return Response({'detail': "disposition_type is required.", 'code': 'decide_type_required'},
                            status=status.HTTP_400_BAD_REQUEST)
        parts = request.data.get('parts')
        dispositions = request.data.get('dispositions')
        if any(v is not None and not isinstance(v, list) for v in (parts, dispositions)):
            return Response({'detail': "parts and dispositions must be lists of ids.", 'code': 'decide_invalid'},
                            status=status.HTTP_400_BAD_REQUEST)
        # Everything is decided only when asked for by name: a request that lost its
        # chosen parts must not scrap the rest (walk 2026-11-18).
        everything = request.data.get('all') is True
        if everything == bool(parts or dispositions):
            return Response({'detail': "Choose the parts to decide, or decide everything still waiting — "
                                       "not both, and not neither.", 'code': 'decide_invalid'},
                            status=status.HTTP_400_BAD_REQUEST)
        signer, err_response = _resolve_disposition_signer(self, request)
        if err_response is not None:
            return err_response
        try:
            decide_ncr(ncr, disposition_type=disposition_type, authorized_by=signer,
                       part_ids=None if everything else (parts or []),
                       disposition_ids=None if everything else (dispositions or []),
                       notes=request.data.get('notes', ''),
                       customer_approval={'reference': request.data.get('customer_approval_reference'),
                                          'date': _approval_date(request)},
                       destruction=_destruction(request))
        except ValueError as e:
            return Response({'detail': str(e), 'code': 'decide_invalid'}, status=status.HTTP_400_BAD_REQUEST)
        ncr.refresh_from_db()
        return Response(NCRSerializer(ncr, context=self.get_serializer_context()).data)

    @extend_schema(
        request=AssignNCRSerializer,
        responses={200: NCRSerializer, 400: OpenApiTypes.OBJECT},
        description="Give the NCR an owner: its containment, CAPA call and every decision under it "
                    "not yet closed go with it.")
    @action(detail=True, methods=['post'], url_path='assign')
    def assign(self, request, pk=None):
        from Tracker.services.qms.ncr import assign_ncr
        ncr = self.get_object()
        req = AssignNCRSerializer(data=request.data, context=self.get_serializer_context())
        req.is_valid(raise_exception=True)
        try:
            ncr = assign_ncr(ncr, req.validated_data['assigned_to'])
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(NCRSerializer(self.get_queryset().get(pk=ncr.pk), context=self.get_serializer_context()).data)

    @extend_schema(request=CorrectContainmentSerializer, responses={200: NCRSerializer, 400: OpenApiTypes.OBJECT},
                   description="Correct recorded containment. The original recorder and date stay; the "
                               "first wording is kept, and the correction says who, when and why.")
    @action(detail=True, methods=['post'], url_path='correct-containment')
    def correct_containment(self, request, pk=None):
        from Tracker.services.qms.ncr import correct_containment
        ncr = self.get_object()
        req = CorrectContainmentSerializer(data=request.data, context=self.get_serializer_context())
        req.is_valid(raise_exception=True)
        v = req.validated_data
        try:
            correct_containment(ncr, action=v['containment_action'],
                                performed_by=v.get('containment_performed_by'),
                                reason=v['reason'], user=request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(NCRSerializer(self.get_queryset().get(pk=ncr.pk), context=self.get_serializer_context()).data)

    @extend_schema(request=AddDefectsToNCRSerializer, responses={200: NCRSerializer, 400: OpenApiTypes.OBJECT},
                   description="Record defects found later on one of the NCR's records (open NCR, "
                               "record not withdrawn). Its severity follows them until decided.")
    @action(detail=True, methods=['post'], url_path='add-defects')
    def add_defects(self, request, pk=None):
        from Tracker.services.qms.ncr import add_defects
        ncr = self.get_object()
        req = AddDefectsToNCRSerializer(data=request.data, context=self.get_serializer_context())
        req.is_valid(raise_exception=True)
        try:
            add_defects(ncr, req.validated_data['report'], req.validated_data['defect_rows'])
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(NCRSerializer(self.get_queryset().get(pk=ncr.pk), context=self.get_serializer_context()).data)

    @extend_schema(request=None, responses={200: NCRSerializer, 400: OpenApiTypes.OBJECT},
                   description="Close every decided decision under the NCR through the completion "
                               "check. All or nothing: a refusal names each one's blockers.")
    @action(detail=True, methods=['post'], url_path='close-decided')
    def close_decided(self, request, pk=None):
        from Tracker.services.qms.ncr import close_decided
        ncr = self.get_object()
        try:
            close_decided(ncr, request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(NCRSerializer(self.get_queryset().get(pk=ncr.pk), context=self.get_serializer_context()).data)

    @extend_schema(request=CombineNCRsSerializer, responses={200: NCRSerializer, 400: OpenApiTypes.OBJECT},
                   description="Combine NCRs into one: their decisions and inspection records move under "
                               "`into`, and each emptied NCR closes as combined into it.")
    @action(detail=False, methods=['post'], url_path='combine')
    def combine(self, request):
        from Tracker.services.qms.ncr import combine_ncrs
        req = CombineNCRsSerializer(data=request.data, context=self.get_serializer_context())
        req.is_valid(raise_exception=True)
        try:
            ncr = combine_ncrs(req.validated_data['into'], req.validated_data['ncrs'], user=request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(NCRSerializer(ncr, context=self.get_serializer_context()).data)

    @extend_schema(request=AddPartsToNCRSerializer, responses={200: NCRSerializer, 400: OpenApiTypes.OBJECT},
                   description="Put more parts on an open NCR: each gets a failed record and a decision "
                               "under it.")
    @action(detail=True, methods=['post'], url_path='add-parts')
    def add_parts(self, request, pk=None):
        from Tracker.services.qms.ncr import add_parts
        ncr = self.get_object()
        req = AddPartsToNCRSerializer(data=request.data, context=self.get_serializer_context())
        req.is_valid(raise_exception=True)
        try:
            add_parts(ncr, req.validated_data['parts'], user=request.user,
                      reason=req.validated_data.get('reason', ''),
                      defects=req.validated_data.get('defect_rows') or None)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        ncr.refresh_from_db()
        return Response(NCRSerializer(ncr, context=self.get_serializer_context()).data)

    @extend_schema(request=None, responses={200: NCRSerializer, 400: OpenApiTypes.OBJECT},
                   description="Containment is done: stamps who recorded it and when.")
    @action(detail=True, methods=['post'], url_path='containment-complete')
    def containment_complete(self, request, pk=None):
        from Tracker.services.qms.ncr import record_containment_complete
        ncr = self.get_object()
        try:
            record_containment_complete(ncr, request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(NCRSerializer(ncr, context=self.get_serializer_context()).data)

    @extend_schema(request=CapaDecisionRequestSerializer, responses={200: NCRSerializer, 400: OpenApiTypes.OBJECT},
                   description="Record that the NCR needs no CAPA, or that the decision is deferred, "
                               "with the reason. (CAPA raised is set by the CAPA.)")
    @action(detail=True, methods=['post'], url_path='capa-decision', parser_classes=[parsers.JSONParser])
    def capa_decision(self, request, pk=None):
        from Tracker.services.qms.capa_decision import record_decision
        ncr = self.get_object()
        req = CapaDecisionRequestSerializer(data=request.data)
        req.is_valid(raise_exception=True)
        try:
            ncr = record_decision(ncr, decision=req.validated_data['decision'],
                                  note=req.validated_data['note'], user=request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(NCRSerializer(ncr, context=self.get_serializer_context()).data)


# What QuarantineDispositionSerializer reads per disposition. The list joins and
# prefetches these; Needs you prefetches them onto the records it lists.
DISPOSITION_SELECT = (
    'assigned_to', 'resolution_completed_by', 'part__part_type', 'part__work_order',
    'ncr__containment_completed_by', 'ncr__raised_by', 'ncr__work_order', 'step',
)
DISPOSITION_PREFETCH = (
    # Defects and annotations: the 3D-annotation check walks them per report.
    'quality_reports__errors', 'quality_reports__annotations',
    'documents', 'ncr__dispositions__part', 'ncr__dispositions__material_lot',
    'ncr__batch_execution__parts',
)


class QuarantineDispositionViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin,
                                   SecondPersonMixin, viewsets.ModelViewSet):
    queryset = QuarantineDisposition.unscoped.all()
    serializer_class = QuarantineDispositionSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]

    # Fields as before (assigned_to__isnull=true is the unassigned queue), plus
    # current_state__in taking repeated values — filters.QuarantineDispositionFilter.
    filterset_class = QuarantineDispositionFilter

    # Search fields should be actual model fields that can be searched
    search_fields = ["disposition_number", "ncr__ncr_number", "ncr__description", "resolution_notes",
                     "assigned_to__first_name",
                     "assigned_to__last_name", "assigned_to__username", "resolution_completed_by__first_name",
                     "resolution_completed_by__last_name", "part__ERP_id", "part__part_type__name"]

    # Fixed duplicate disposition_number in ordering_fields
    ordering_fields = ["disposition_number", "current_state", "created_at", "updated_at", "resolution_completed_at"]
    ordering = ["-updated_at"]

    # Closing a disposition is a deliberate, permission-gated action (not just a
    # CRUD PATCH). `close_disposition` is the declared marker perm; enforced here.
    # `close`/`decide` are CRUD-exempt so they're gated solely by their own perm —
    # a closer/authorizer shouldn't also need `add_quarantinedisposition`.
    action_permissions = {
        'close': ['close_disposition'],
        # Reopening one closed by mistake is the QA manager's call (the SoD tier).
        'reopen': ['approve_disposition'],
        # So is correcting a lot decision already carried out (user ruling 2026-12-15).
        'correct_decision': ['approve_disposition'],
    }
    crud_exempt_actions = {'close', 'decide', 'reopen', 'correct_decision'}

    # The disposition DECISION (choosing the disposition_type) is the authorized
    # act under AS9100/ISO 9001 8.7 & 21 CFR 820.90 — the record must carry the
    # signature of the individual authorizing it. `decide` lives in cosign_actions
    # (not action_permissions) because it admits a **second person**: an inspector
    # at the keyboard may POST provided an authorized colleague supplies
    # `cosign_email` / `cosign_password`. `permissions.py` admits the request when
    # either could hold `approve_disposition`; `_resolve_signer` does the actual
    # verification and decides who the decision is attributed to. (The serializer
    # makes disposition_type read-only on update, so a plain PATCH can't bypass.)
    cosign_actions = {
        'decide': 'approve_disposition',
    }

    def get_queryset(self):
        """Apply tenant scoping first, then SecureModel filtering for user-specific access"""
        if getattr(self, 'swagger_fake_view', False):
            return QuarantineDisposition.objects.none()
        qs = super().get_queryset()
        # distinct(): the quality_reports__material_lot filters join the M2M, which
        # can otherwise yield a disposition once per matching quality report.
        # The NCR's parts (affected_parts), its containment name and the work order are
        # read per row: fetched once for the page.
        return qs.select_related(*DISPOSITION_SELECT).prefetch_related(*DISPOSITION_PREFETCH).distinct()

    @extend_schema(
        request=None,
        responses={200: QuarantineDispositionSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='close')
    def close(self, request, pk=None):
        """Complete (close) a disposition. Gated by `close_disposition` via
        action_permissions; delegates to the resolution service which enforces
        the completion blockers."""
        from Tracker.services.qms.disposition import complete_disposition_resolution
        disposition = self.get_object()
        try:
            complete_disposition_resolution(disposition, request.user)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(disposition).data)

    @extend_schema(
        request=inline_serializer(name="ReopenDispositionRequest", fields={"reason": serializers.CharField()}),
        responses={200: QuarantineDispositionSerializer, 400: OpenApiTypes.OBJECT},
        description="Reopen a disposition closed by mistake, with a reason. It can then be "
                    "re-decided or completed again; a scrapped part stays scrapped until then.",
    )
    @action(detail=True, methods=['post'], url_path='reopen')
    def reopen(self, request, pk=None):
        from Tracker.services.qms.disposition import reopen_disposition
        try:
            disposition = reopen_disposition(self.get_object(), request.user, request.data.get('reason', ''))
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(disposition).data)

    @extend_schema(
        request=inline_serializer(name="CorrectDecisionRequest", fields={
            "disposition_type": serializers.ChoiceField(
                choices=[c for c, _ in QuarantineDisposition.DISPOSITION_TYPES]),
            "reason": serializers.CharField(),
            "customer_approval_reference": serializers.CharField(required=False, allow_blank=True),
            # A correction to Scrap on a destroy order records the destruction, as decide does.
            **core_scrap_fields(),
        }),
        responses={200: QuarantineDispositionSerializer, 400: OpenApiTypes.OBJECT},
        description="Correct a decision already carried out, on a part or a lot (QA manager): "
                    "refused where it can't come back; recorded as a correction.",
    )
    @action(detail=True, methods=['post'], url_path='correct_decision')
    def correct_decision(self, request, pk=None):
        from Tracker.services.qms.disposition import correct_decision
        try:
            disposition = correct_decision(
                self.get_object(), disposition_type=request.data.get('disposition_type', ''),
                user=request.user, reason=request.data.get('reason', ''),
                customer_approval={'reference': request.data.get('customer_approval_reference')},
                destruction=_destruction(request))
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(disposition).data)

    def _resolve_signer(self, request):
        return _resolve_disposition_signer(self, request)

    @extend_schema(
        description="Authorize a disposition decision (set the disposition_type). "
                    "Gated by approve_disposition, co-signable. USE_AS_IS / REPAIR "
                    "require a customer/design-approval reference.",
        request={"application/json": {"type": "object", "properties": _DECIDE_PROPERTIES,
                                      "required": ["disposition_type"]}},
        responses={200: dict},
    )
    @action(detail=True, methods=['post'], url_path='decide')
    def decide(self, request, pk=None):
        """Authorize and record the disposition decision (the disposition_type).

        The disposition_type is not writable via PATCH (the serializer makes it
        read-only on update); this is the one authorized path to set/change it.
        Delegates to `decide_disposition`, attributing the decision to the
        resolved signer (caller or inline co-signer)."""
        from Tracker.services.qms.disposition import decide_and_route
        disposition = self.get_object()

        disposition_type = request.data.get('disposition_type')
        if not disposition_type:
            return Response({'detail': "disposition_type is required.", 'code': 'decide_type_required'},
                            status=status.HTTP_400_BAD_REQUEST)

        signer, err_response = self._resolve_signer(request)
        if err_response is not None:
            return err_response

        customer_approval = {
            'reference': request.data.get('customer_approval_reference'),
            'date': _approval_date(request),
        }
        try:
            # Decide, then route (the one call): the routing used to wait for the form's
            # PATCH, so an API decision left the part where it was.
            decide_and_route(
                disposition,
                disposition_type=disposition_type,
                authorized_by=signer,
                notes=request.data.get('notes', ''),
                customer_approval=customer_approval,
                destruction=_destruction(request),
            )
        except ValueError as e:
            return Response({'detail': str(e), 'code': 'decide_invalid'},
                            status=status.HTTP_400_BAD_REQUEST)

        return Response(self.get_serializer(disposition).data)


def _approval_date(request):
    """The customer-approval date of a decision, parsed — a raw string went into the
    DateField, and one that wasn't a date was a 500 on save (sibling of round 3, 3)."""
    raw = request.data.get('customer_approval_date')
    if raw in (None, ''):
        return None
    return serializers.DateField().run_validation(raw)


class ApprovedSourceGrantSerializer(serializers.Serializer):
    """Granting a supplier qualification or part approval: parsed here, so the service
    gets dates and a boolean. The raw strings reached it — '2099-01-01' < date was a 500,
    and bool('false') granted CONDITIONAL (quality hunt 2 round 3, 3)."""
    conditional = serializers.BooleanField(required=False, default=False)
    effective_date = serializers.DateField(required=False, allow_null=True, default=None)
    expiry_date = serializers.DateField(required=False, allow_null=True, default=None)


class SupplierQualificationViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """Approved-supplier-list / qualification records. CRUD plus lifecycle actions
    (grant / suspend / disqualify) that delegate to the qualification service.
    `grant` is gated by the `approve_supplierqualification` marker perm."""
    queryset = SupplierQualification.unscoped.all()
    serializer_class = SupplierQualificationSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_fields = ['supplier', 'scope_type', 'part_type', 'status', 'basis']
    search_fields = ['qualification_number', 'scope_label', 'supplier__name', 'part_type__name']
    ordering_fields = ['qualification_number', 'status', 'expiry_date', 'created_at', 'updated_at']
    ordering = ['-updated_at']

    action_permissions = {
        'grant': ['approve_supplierqualification'],
        # suspend/disqualify mutate an existing record → change, not add (the CRUD default).
        'suspend': ['change_supplierqualification'],
        'disqualify': ['change_supplierqualification'],
    }
    crud_exempt_actions = {'grant', 'suspend', 'disqualify'}

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return SupplierQualification.objects.none()
        return super().get_queryset().select_related('supplier', 'part_type', 'qualified_by')

    # Undeclared, the body fell back to SupplierQualificationSerializer — which requires the
    # record's own identifying fields — so the generated client rejected
    # {conditional, effective_date, expiry_date} before any request was sent.
    @extend_schema(
        request=ApprovedSourceGrantSerializer,
        responses={200: SupplierQualificationSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='grant')
    def grant(self, request, pk=None):
        """Grant (approve) a qualification. Body: {conditional?, effective_date?, expiry_date?}."""
        from Tracker.services.qms import supplier_qualification as svc
        qualification = self.get_object()
        body = ApprovedSourceGrantSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            svc.grant(qualification, user=request.user, **body.validated_data)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(qualification).data)

    @extend_schema(
        request=inline_serializer(
            name='SupplierQualificationSuspendRequest',
            fields={'reason': serializers.CharField(required=False, allow_blank=True)},
        ),
        responses={200: SupplierQualificationSerializer},
    )
    @action(detail=True, methods=['post'], url_path='suspend')
    def suspend(self, request, pk=None):
        from Tracker.services.qms import supplier_qualification as svc
        qualification = self.get_object()
        svc.suspend(qualification, user=request.user, reason=request.data.get('reason', ''))
        return Response(self.get_serializer(qualification).data)

    @extend_schema(
        request=inline_serializer(
            name='SupplierQualificationDisqualifyRequest',
            fields={'reason': serializers.CharField(required=False, allow_blank=True)},
        ),
        responses={200: SupplierQualificationSerializer},
    )
    @action(detail=True, methods=['post'], url_path='disqualify')
    def disqualify(self, request, pk=None):
        from Tracker.services.qms import supplier_qualification as svc
        qualification = self.get_object()
        svc.disqualify(qualification, user=request.user, reason=request.data.get('reason', ''))
        return Response(self.get_serializer(qualification).data)

    @extend_schema(
        responses=QualificationStatusSerializer,
        parameters=[
            OpenApiParameter(name='supplier', description='Supplier id (required)', required=True, type=str),
            OpenApiParameter(name='part_type', description='Part type id (PART_TYPE scope)', required=False, type=str),
            OpenApiParameter(name='commodity', description='Commodity label (COMMODITY scope)', required=False, type=str),
            OpenApiParameter(name='special_process', description='Special-process label', required=False, type=str),
        ],
    )
    @action(detail=False, methods=['get'], url_path='status')
    def status_for(self, request):
        """Resolve a supplier's qualification standing for a scope — for badges /
        the receiving banner. ?supplier=&part_type= (or &commodity / &special_process)."""
        from Tracker.models import Companies, PartTypes
        from Tracker.services.qms import supplier_qualification as svc

        supplier_id = request.query_params.get('supplier')
        if not supplier_id:
            return Response({'detail': 'supplier is required'}, status=status.HTTP_400_BAD_REQUEST)
        supplier = Companies.objects.filter(pk=supplier_id).first()
        part_type = None
        pt_id = request.query_params.get('part_type')
        if pt_id:
            part_type = PartTypes.objects.filter(pk=pt_id).first()
        standing = svc.resolve_status(
            supplier=supplier, part_type=part_type,
            commodity=request.query_params.get('commodity'),
            special_process=request.query_params.get('special_process'),
        )
        return Response(QualificationStatusSerializer(standing).data)


class PartApprovalViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """Part-approval (PPAP / FAI) records: a (part_type, supplier) approved for
    production. CRUD plus lifecycle actions (grant / suspend / disqualify) that
    delegate to the part-approval service. `grant` is gated by the
    `approve_partapproval` marker perm."""
    queryset = PartApproval.unscoped.all()
    serializer_class = PartApprovalSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_fields = ['part_type', 'supplier', 'approval_type', 'status']
    search_fields = ['approval_number', 'part_type__name', 'supplier__name']
    ordering_fields = ['approval_number', 'status', 'expiry_date', 'created_at', 'updated_at']
    ordering = ['-updated_at']

    action_permissions = {
        'grant': ['approve_partapproval'],
        # suspend/disqualify mutate an existing record → change, not add (the CRUD default).
        'suspend': ['change_partapproval'],
        'disqualify': ['change_partapproval'],
    }
    crud_exempt_actions = {'grant', 'suspend', 'disqualify'}

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return PartApproval.objects.none()
        return super().get_queryset().select_related('part_type', 'supplier', 'approved_by')

    # Undeclared, the body fell back to PartApprovalSerializer — which requires the
    # record's own identifying fields — so the generated client rejected
    # {conditional, effective_date, expiry_date} before any request was sent.
    @extend_schema(
        request=ApprovedSourceGrantSerializer,
        responses={200: PartApprovalSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='grant')
    def grant(self, request, pk=None):
        """Grant (approve) a part approval. Body: {conditional?, effective_date?, expiry_date?}."""
        from Tracker.services.qms import part_approval as svc
        approval = self.get_object()
        body = ApprovedSourceGrantSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            svc.grant(approval, user=request.user, **body.validated_data)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(approval).data)

    @extend_schema(
        request=inline_serializer(
            name='PartApprovalSuspendRequest',
            fields={'reason': serializers.CharField(required=False, allow_blank=True)},
        ),
        responses={200: PartApprovalSerializer},
    )
    @action(detail=True, methods=['post'], url_path='suspend')
    def suspend(self, request, pk=None):
        from Tracker.services.qms import part_approval as svc
        approval = self.get_object()
        svc.suspend(approval, user=request.user, reason=request.data.get('reason', ''))
        return Response(self.get_serializer(approval).data)

    @extend_schema(
        request=inline_serializer(
            name='PartApprovalDisqualifyRequest',
            fields={'reason': serializers.CharField(required=False, allow_blank=True)},
        ),
        responses={200: PartApprovalSerializer},
    )
    @action(detail=True, methods=['post'], url_path='disqualify')
    def disqualify(self, request, pk=None):
        from Tracker.services.qms import part_approval as svc
        approval = self.get_object()
        svc.disqualify(approval, user=request.user, reason=request.data.get('reason', ''))
        return Response(self.get_serializer(approval).data)

    @extend_schema(
        responses=PartApprovalStatusSerializer,
        parameters=[
            OpenApiParameter(name='part_type', description='Part type id (required)', required=True, type=str),
            OpenApiParameter(name='supplier', description='Supplier id (required)', required=True, type=str),
        ],
    )
    @action(detail=False, methods=['get'], url_path='status')
    def status_for(self, request):
        """Resolve a (part_type, supplier) approval standing — for badges / the
        receiving banner. ?part_type=&supplier= (both required)."""
        from Tracker.models import Companies, PartTypes
        from Tracker.services.qms import part_approval as svc

        pt_id = request.query_params.get('part_type')
        supplier_id = request.query_params.get('supplier')
        if not pt_id or not supplier_id:
            return Response({'detail': 'part_type and supplier are required'},
                            status=status.HTTP_400_BAD_REQUEST)
        part_type = PartTypes.objects.filter(pk=pt_id).first()
        supplier = Companies.objects.filter(pk=supplier_id).first()
        standing = svc.resolve_status(part_type=part_type, supplier=supplier)
        return Response(PartApprovalStatusSerializer(standing).data)


# ===== SAMPLING VIEWSETS =====

class SamplingRuleSetViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    queryset = SamplingRuleSet.unscoped.all()
    serializer_class = SamplingRuleSetSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_fields = ["part_type", "process", "step", "active", "version"]
    ordering_fields = ["id", "name", "version", "created_at"]
    ordering = ["name"]
    search_fields = ["name", "origin"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return SamplingRuleSet.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs

    # Sampling is routing content: an approved version's changes through a process change.
    def perform_create(self, serializer):
        _require_ruleset_editable(step=serializer.validated_data.get('step'))
        super().perform_create(serializer)

    # Going live and being deleted go through the services, which handle the peers,
    # the fallback and its triggers, and re-judge the parts at the step.
    def perform_update(self, serializer):
        _require_ruleset_editable(serializer.instance)
        # Moving it onto another step is checked against that step too.
        _require_ruleset_editable(step=serializer.validated_data.get('step'))
        active = serializer.validated_data.get('active')
        going_live = active is True and not serializer.instance.active
        going_off = active is False and serializer.instance.active
        if going_live or going_off:
            serializer.validated_data.pop('active')
        super().perform_update(serializer)
        from Tracker.services.mes import sampling_ruleset as svc
        if going_live:
            svc.activate_sampling_ruleset(serializer.instance, user=self.request.user)
        elif going_off:
            svc.deactivate_sampling_ruleset(serializer.instance, user=self.request.user)

    def perform_destroy(self, instance):
        _require_ruleset_editable(instance)
        from Tracker.services.mes.sampling_ruleset import archive_sampling_ruleset
        archive_sampling_ruleset(instance, user=self.request.user)

    @extend_schema(responses={200: inline_serializer(name="SamplingRuleChange", many=True, fields={
        "id": serializers.IntegerField(),
        "timestamp": serializers.DateTimeField(),
        "action": serializers.ChoiceField(choices=["created", "changed", "removed"]),
        "actor_name": serializers.CharField(allow_null=True),
        "rule_id": serializers.CharField(),
        "rule_type": serializers.CharField(allow_null=True),
        "changes": serializers.DictField(),
    })})
    @action(detail=True, methods=['get'], url_path='rule-history', pagination_class=None)
    def rule_history(self, request, pk=None):
        """Changes to this rule set's rules — added, changed, removed. A plan tightened
        from every 4th to every 2nd part is a change to a rule, not to the set, so the
        set's own history said "No recorded changes" (user decision 2026-10-20: the set's
        History includes its rules)."""
        from auditlog.models import LogEntry
        from django.contrib.contenttypes.models import ContentType
        from django.db.models import Q
        rule_set = self.get_object()
        rules = {str(r.pk): r.rule_type for r in
                 SamplingRule.unscoped.filter(ruleset=rule_set)}  # tenant-safe: scoped by the set FK, archived included
        ct = ContentType.objects.get_for_model(SamplingRule)
        set_id = str(rule_set.pk)
        entries = (LogEntry.objects  # tenant-safe: rows of this set's rules (pks above, or the set id in a delete's changes)
                   .filter(content_type=ct)
                   .filter(Q(object_pk__in=list(rules)) | Q(changes__ruleset__0=set_id) | Q(changes__ruleset__1=set_id))
                   .select_related('actor').order_by('-timestamp')[:200])
        kind = {0: "created", 1: "changed", 2: "removed"}
        out = []
        for e in entries:
            changes = e.changes if isinstance(e.changes, dict) else {}
            rule_type = rules.get(e.object_pk)
            if rule_type is None and isinstance(changes.get('rule_type'), list):
                rule_type = next((v for v in changes['rule_type'] if v and v != 'None'), None)
            out.append({
                "id": e.id, "timestamp": e.timestamp, "action": kind.get(e.action, "changed"),
                "actor_name": (e.actor.get_full_name() or e.actor.get_username()) if e.actor_id else None,
                "rule_id": e.object_pk, "rule_type": rule_type,
                "changes": {k: v for k, v in changes.items()
                            if k not in ('id', 'tenant', 'created_at', 'updated_at', 'ruleset', 'archived')},
            })
        return Response(out)


class SamplingSeverityStateViewSet(TenantScopedMixin, ListMetadataMixin, viewsets.ReadOnlyModelViewSet):
    """Read-only runtime Z1.4 severity state per (receiving step, supplier).

    Mutations belong exclusively to the switching engine
    (`services.qms.severity_switching.update_after_lot`) — this surface exists
    so inspector/supplier views can show the effective severity and the
    switch-back position instead of hiding the machinery (the SAP-QM opacity
    problem from the round-4 research).
    """
    queryset = SamplingSeverityState.unscoped.all()
    serializer_class = SamplingSeverityStateSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ["step", "supplier", "severity", "discontinued"]
    ordering_fields = ["severity_since", "updated_at"]
    ordering = ["-updated_at"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return SamplingSeverityState.objects.none()
        return super().get_queryset().select_related('step', 'supplier')


# The one sheet sampling rulesets import from and export to: each row a rule, its
# ruleset named by part type + step + supplier + name (see services.mes.sampling_import).
# Export labels ARE the import column names, so an exported file imports back.
_SAMPLING_STEP_REF = 'ruleset__step__ref'
_SAMPLING_SHEET = [
    ('ruleset__part_type__ref', 'part_type'), (_SAMPLING_STEP_REF, 'step'),
    ('ruleset__supplier__name', 'supplier'), ('ruleset__name', 'ruleset'),
    ('order', 'order'), ('rule_type', 'rule_type'), ('value', 'value'),
]


def _sampling_template():
    from Tracker.services.template_generator import TemplateField, TemplateGenerator
    help_text = {
        'part_type': "The ruleset's part type (name or ERP id) — on every row of its ruleset",
        'step': "The ruleset's step: Process > Step",
        'supplier': "Receiving plans only: the supplier it applies to (blank = all suppliers)",
        'ruleset': "The ruleset's name",
        'order': "Evaluation order within the ruleset (0 first; blank = row order)",
        'rule_type': "The sampling rule type",
        'value': "The rule's number (N, percent…) where its type takes one",
    }
    required = {'part_type', 'step', 'ruleset', 'rule_type'}
    return TemplateGenerator(
        model_name="SamplingRules",
        description=("One row per sampling rule. The file is the COMPLETE rule list for each "
                     "ruleset it names; an import makes an inactive draft, never activates it."),
        fields=[TemplateField(col, required=col in required, description=help_text.get(col, ''))
                for _, col in _SAMPLING_SHEET])


class SamplingRuleViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                          viewsets.ModelViewSet):
    """Sampling rules — and sampling ruleset import/export, one sheet of rules."""
    queryset = SamplingRule.unscoped.all()
    serializer_class = SamplingRuleSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_fields = ["ruleset", "rule_type"]
    ordering_fields = ["id", "order", "created_at"]
    ordering = ["order"]
    search_fields = ["rule_type", "ruleset__name"]

    export_fields = [path for path, _ in _SAMPLING_SHEET]
    export_field_labels = {path: col for path, col in _SAMPLING_SHEET}
    # The parent ruleset's identity, on every row.
    export_extra_paths = frozenset({'ruleset__part_type__ref', _SAMPLING_STEP_REF,
                                    'ruleset__supplier__name', 'ruleset__name'})
    # The ruleset's part type by its ERP id (names repeat), as an import reads it back.
    export_virtual_columns = {'ruleset__part_type__ref': ('item_ref', 'ruleset__part_type')}
    export_filename = 'sampling_rules'
    csv_template_generator = _sampling_template()
    # The import runs through services.mes.sampling_import; this importer only tells the
    # template and preview which columns it reads beyond the rule's own fields.
    csv_import_serializer = create_import_serializer_for_model(
        SamplingRule, meta={'import_only_fields': ['part_type', 'step', 'supplier']})

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return SamplingRule.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs

    # A rule is its ruleset's content: locked with it (_require_ruleset_editable).
    def perform_create(self, serializer):
        _require_ruleset_editable(serializer.validated_data.get('ruleset'))
        super().perform_create(serializer)

    def perform_update(self, serializer):
        _require_ruleset_editable(serializer.instance.ruleset)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        _require_ruleset_editable(instance.ruleset)
        super().perform_destroy(instance)

    def get_export_queryset(self):
        """The rules of rulesets in force (active) only — drafts and superseded rulesets
        would put two versions of one ruleset in the file."""
        return (super().get_export_queryset()
                .filter(archived=False, ruleset__archived=False, ruleset__active=True)
                .order_by('ruleset__part_type__name', 'ruleset__step__name',
                          'ruleset__name', 'order'))

    def prepare_export_data(self, queryset, fields, apply_labels=True):
        """The ruleset's step as `Process > Step` — the export's own step-ref columns
        cover a rule's own foreign keys only, not its ruleset's."""
        from Tracker.services.step_refs import step_refs
        if _SAMPLING_STEP_REF not in fields:
            return super().prepare_export_data(queryset, fields, apply_labels=apply_labels)
        base = ['ruleset__step' if f == _SAMPLING_STEP_REF else f for f in fields]
        df = super().prepare_export_data(queryset, base, apply_labels=False)
        refs = {str(k): v for k, v in step_refs(
            queryset.values_list('ruleset__step', flat=True)).items()}
        if 'ruleset__step' in df.columns:
            df['ruleset__step'] = df['ruleset__step'].map(lambda v: refs.get(str(v), v))
            df = df.rename(columns={'ruleset__step': _SAMPLING_STEP_REF})
        if apply_labels:
            labels = self.get_export_field_labels()
            df = df.rename(columns={c: labels[c] for c in df.columns if c in labels})
        return df

    def _process_import_inline(self, rows, mode, serializer_class, tenant, user):
        """A ruleset's rules import together (services.mes.sampling_import), not row by row."""
        from django.db import transaction
        from Tracker.services.mes.sampling_import import import_sampling_rows
        with transaction.atomic():
            body = import_sampling_rows(rows, tenant=tenant, user=user,
                                        context=self.get_serializer_context())
        return Response(body, status=status.HTTP_207_MULTI_STATUS)

    def _queue_background_import(self, rows, mode, serializer_class, tenant, user):
        # Each ruleset must land whole, so the file is imported inline however many rows
        # it has (the upload cap still applies).
        return self._process_import_inline(rows, mode, serializer_class, tenant, user)


class MeasurementDefinitionFilter(django_filters.FilterSet):
    # Traversal filter — measurement definitions belong to a step; scoping to
    # a whole process's worth of defs (all steps in an Injector Reman routing,
    # for example) is what the WO Detail measurement widget wants. Steps are
    # shared across process versions via the ProcessStep junction table, so
    # the join goes step -> process_memberships -> process; a single step in
    # multiple processes still resolves cleanly.
    step__process = django_filters.UUIDFilter(
        field_name="step__process_memberships__process",
        distinct=True,
    )

    class Meta:
        model = MeasurementDefinition
        fields = ["step__name", "label", "step"]


class MeasurementsDefinitionViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, CSVImportMixin,
                                    DataExportMixin, viewsets.ModelViewSet):
    queryset = MeasurementDefinition.unscoped.all()
    serializer_class = MeasurementDefinitionSerializer
    # A measurement is its label at its step (`Process > Step`); the gauges are found by
    # serial number, then name. Edits version the way the API's do
    # (MeasurementDefinitionSerializer.update).
    csv_import_serializer = create_import_serializer_for_model(
        MeasurementDefinition, lookup_fields=['id', ('step', 'label')])
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_class = MeasurementDefinitionFilter
    ordering_fields = ["step__name", "label"]
    ordering = ["label"]
    search_fields = ["label", "step__name", "step"]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return MeasurementDefinition.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        # The list shows current versions (the measurements page marked superseded rows
        # instead); an old version stays retrievable by id, since history points at it.
        if self.action == 'list':
            qs = qs.filter(is_current_version=True)
        return qs

    # A definition is step content: an approved version's step keeps its own.
    def perform_create(self, serializer):
        _require_step_content_editable(serializer.validated_data.get('step'))
        super().perform_create(serializer)

    def perform_update(self, serializer):
        _require_step_content_editable(serializer.instance.step)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        _require_step_content_editable(instance.step)
        super().perform_destroy(instance)


def _require_step_content_editable(step):
    """Refuse a content edit on a step row an approved process version uses."""
    from rest_framework.exceptions import ValidationError
    if step is not None and not step.is_editable:
        raise ValidationError({"step": (
            "This step is part of an approved process version. Open it from a draft of "
            "the process to change it; the draft gets its own copy.")})


def _require_ruleset_editable(ruleset=None, *, step=None):
    """Sampling is routing content (change-control round 4b): a ruleset of a step an
    approved version uses changes through a process change, on the draft's copy of the
    step — the ruleset and rule endpoints edited the live version in place."""
    _require_step_content_editable(ruleset.step if ruleset is not None else step)


# Legacy `NotificationPreferenceViewSet` removed — the only path it served
# was user-configured WEEKLY_REPORT notifications, replaced by the
# NotificationSchedule system. Customer-facing weekly setup lives on
# /profile via NotificationPreferencesCard, which now uses
# `usePersonalSchedule*` and `PersonalScheduleSheet`.


# ===== CAPA VIEWSETS =====

class CAPAFilterSet(django_filters.FilterSet):
    """CAPA filters, with `status` resolved against the computed status.

    `CAPASerializer.get_status` returns `CAPA.computed_status`, so the stored
    `status` column is not what any client displays. Filtering the stored
    column while rendering the computed one meant filtering by a visible
    status returned the wrong rows. This routes `status` through
    `CAPA.computed_status_annotation()` so the filter and the column agree.
    """
    status = django_filters.ChoiceFilter(
        choices=CapaStatus.choices,
        method='filter_computed_status',
        label='Status (computed)',
    )

    class Meta:
        model = CAPA
        fields = ['status', 'capa_type', 'severity', 'assigned_to',
                  'initiated_by', 'supplier']

    def filter_computed_status(self, queryset, name, value):
        return (
            queryset
            .annotate(_computed_status=CAPA.computed_status_annotation())
            .filter(_computed_status=value)
        )


@extend_schema_view(
    list=extend_schema(
        description="List CAPAs with filtering and search",
        # status / capa_type / severity / assigned_to are NOT declared here on
        # purpose. They come from CAPAFilterSet, and declaring them by hand
        # overrode the filterset-derived schema with a bare `type=str` -- so the
        # generated client typed them as plain strings and a bogus value sailed
        # past validation into a 400 from the server.
        #
        # The hand-written value lists had also drifted: capa_type documented
        # (CORRECTIVE, PREVENTIVE) against five real choices, and severity
        # documented (LOW, MEDIUM, HIGH, CRITICAL) against the actual
        # CRITICAL/MAJOR/MINOR -- three of those four values do not exist. A
        # hand-maintained copy of a choice list is a copy that goes stale.
        #
        # `overdue` stays: it is read straight off query_params in get_queryset,
        # so nothing else can see it.
        parameters=[
            OpenApiParameter(name='overdue', description='Show only overdue CAPAs', required=False, type=bool),
            OpenApiParameter(name='needs_my_approval', description='Only CAPAs waiting on my approval',
                             required=False, type=bool),
        ]
    ),
    create=extend_schema(description="Create a new CAPA"),
    retrieve=extend_schema(description="Retrieve a specific CAPA"),
    update=extend_schema(description="Update a CAPA"),
    partial_update=extend_schema(description="Partially update a CAPA"),
    destroy=extend_schema(description="Soft delete a CAPA")
)
class CAPAViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing CAPAs (Corrective and Preventive Actions).

    CAPAs track the full lifecycle from problem identification through
    root cause analysis, corrective actions, verification, and closure.
    """
    queryset = CAPA.unscoped.all()
    serializer_class = CAPASerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = CAPAFilterSet
    search_fields = ['capa_number', 'problem_statement', 'immediate_action']
    ordering_fields = ['initiated_date', 'due_date', 'completed_date', 'capa_number', 'severity',
                       'created_at']
    ordering = ['-initiated_date']
    pagination_class = LimitOffsetPagination

    # Formally raising a CAPA is a governance-heavy commitment (RCA required,
    # effectiveness verification, audit trail) — restrict beyond the raw
    # add_capa CRUD gate. Sibling to verify_capa;
    # granted to QA staff and supervisors but not to floor operators. Editing
    # an existing CAPA (change_capa) is still open — anyone can help fill in
    # a draft an authorized initiator opened.
    action_permissions = {
        'create': ['initiate_capa'],
    }

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return CAPA.objects.none()

        # Apply tenant scoping first, then user filtering
        queryset = super().get_queryset()
        queryset = queryset.select_related(
            'initiated_by', 'assigned_to', 'verified_by', 'approved_by',
            'part', 'step', 'work_order',
        ).prefetch_related(
            # Deleted (archived) tasks aren't the CAPA's: the nested `tasks` listed them.
            models.Prefetch('tasks', queryset=CapaTasks.objects.filter(archived=False)  # tenant-safe: FK to scoped CAPAs
                            .select_related('assigned_to', 'completed_by')
                            .prefetch_related('assignees__user')),
            # What the nested RCA and verification serializers read, per record.
            'rca_records__conducted_by', 'rca_records__root_cause_verified_by',
            'rca_records__quality_reports', 'rca_records__dispositions',
            'rca_records__root_causes', 'rca_records__five_whys', 'rca_records__fishbone',
            'verifications__verified_by',
            # Affected parts, work orders and NCR refs are read off these per row.
            'ncrs__dispositions', 'ncrs__reports', 'dispositions', 'quality_reports',
        )

        # Filter for overdue CAPAs if requested
        overdue = self.request.query_params.get('overdue', '').lower() == 'true'
        if overdue:
            # Expressed in SQL rather than by pulling every CAPA into Python and
            # re-querying by id. CAPA.is_overdue() is: not CLOSED, has a due
            # date, and that date has passed -- all three are expressible, so
            # the scan bought nothing and the rebuild dropped the select_related
            # / prefetch_related applied above.
            queryset = queryset.open().filter(
                due_date__isnull=False,
                due_date__lt=tenant_today(self.tenant),
            )

        # Filter for CAPAs needing current user's approval
        needs_my_approval = self.request.query_params.get('needs_my_approval', '').lower() == 'true'
        if needs_my_approval:
            from Tracker.models.core import ApprovalRequest
            from django.contrib.contenttypes.models import ContentType

            capa_ct = ContentType.objects.get_for_model(CAPA)
            user = self.request.user

            # Find pending approval requests for CAPAs where user is an approver (tenant-scoped groups)
            user_groups = user.get_tenant_groups() if hasattr(user, 'get_tenant_groups') else []
            user_group_ids = [g.id for g in user_groups]
            pending_approval_capa_ids = self.qs_for_user(ApprovalRequest).filter(
                content_type=capa_ct,
                status='PENDING'
            ).filter(
                models.Q(approver_assignments__user=user) |
                models.Q(group_assignments__group_id__in=user_group_ids)
            ).exclude(
                responses__approver=user  # Exclude if user already responded
            ).values_list('object_id', flat=True).distinct()

            # Convert string object_ids to UUIDs for proper comparison
            from uuid import UUID
            uuid_ids = [UUID(oid) for oid in pending_approval_capa_ids if oid]
            queryset = queryset.filter(id__in=uuid_ids)

        return queryset

    def _check_self_verification_switch(self, serializer, capa):
        from rest_framework.exceptions import PermissionDenied
        from Tracker.services.qms.capa import self_verification_switch_refusal
        if 'allow_self_verification' not in serializer.validated_data:
            return
        refusal = self_verification_switch_refusal(
            self.request.user, capa, serializer.validated_data['allow_self_verification'])
        if refusal:
            raise PermissionDenied(refusal)

    def perform_create(self, serializer):
        """Auto-generate CAPA number and set initiated_by"""
        from django.utils import timezone
        self._check_self_verification_switch(serializer, None)
        capa_type = serializer.validated_data.get('capa_type')
        initiated_date = tenant_today(self.tenant)
        capa = serializer.save(
            initiated_by=self.request.user,
            capa_number=CAPA.generate_capa_number(capa_type, initiated_date)
        )
        # The reports this CAPA was raised for now say so (CAPA raised).
        from Tracker.services.qms.capa_decision import stamp_promoted
        stamp_promoted(capa, self.request.user)

    def perform_update(self, serializer):
        self._check_self_verification_switch(serializer, serializer.instance)
        # Linking NCRs, or the records and decisions behind them, IS the CAPA decision on
        # those NCRs, so it needs what that decision needs (user ruling 2026-11-18, R2).
        capa = serializer.instance
        links = ('quality_reports', 'dispositions', 'ncrs')
        before = {f: set(getattr(capa, f).values_list('pk', flat=True)) for f in links}
        sent = {f: {getattr(o, 'pk', o) for o in serializer.validated_data[f]}
                for f in links if f in serializer.validated_data}
        if any(sent[f] != before[f] for f in sent) and not self.request.user.has_tenant_perm('initiate_capa'):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Linking NCRs or their records to a CAPA is the CAPA decision on "
                                   "them — it needs the permission to raise a CAPA.")
        # A report linked to the CAPA later says CAPA raised too; an NCR unlinked from
        # every CAPA is undecided again.
        from Tracker.services.qms.capa_decision import stamp_promoted, unstamp_unlinked
        capa = serializer.save()
        stamp_promoted(capa, self.request.user)
        unstamp_unlinked(before['ncrs'] - set(capa.ncrs.values_list('pk', flat=True)))

    @action(detail=True, methods=['get'], url_path='blocking-items')
    def blocking_items(self, request, pk=None):
        """Get list of blocking items preventing closure"""
        capa = self.get_object()
        blocking = capa.get_blocking_items()
        return Response({'blocking_items': blocking})

    @action(detail=True, methods=['get'], url_path='completion-percentage')
    def completion_percentage(self, request, pk=None):
        """Get completion percentage of CAPA tasks"""
        capa = self.get_object()
        # `get_completion_percentage` doesn't exist: this was a 500 (hunt #17).
        percentage = capa.calculate_completion_percentage()
        return Response({'completion_percentage': percentage})

    @extend_schema(
        parameters=[
            OpenApiParameter('supplier', str, description='Filter stats to a supplier (SCAR drill-in).'),
            OpenApiParameter('capa_type', str, description='Filter stats to a CAPA type.'),
        ],
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'total': {'type': 'integer'},
                    'by_status': {
                        'type': 'object',
                        'properties': {
                            'OPEN': {'type': 'integer'},
                            'IN_PROGRESS': {'type': 'integer'},
                            'PENDING_VERIFICATION': {'type': 'integer'},
                            'CLOSED': {'type': 'integer'},
                            'CANCELLED': {'type': 'integer'},
                        }
                    },
                    'by_severity': {
                        'type': 'object',
                        'properties': {
                            'CRITICAL': {'type': 'integer'},
                            'MAJOR': {'type': 'integer'},
                            'MINOR': {'type': 'integer'},
                        }
                    },
                    'overdue': {'type': 'integer'},
                }
            }
        }
    )
    @action(detail=False, methods=['get'], url_path='stats')
    def stats(self, request):
        """Get aggregated CAPA statistics for dashboard display.

        Honors the same query-param filters as the list endpoint (supplier,
        capa_type, status, severity, …) so a scoped list and its stat cards agree.
        """
        from django.utils import timezone
        from Tracker.models.qms import CapaStatus, CapaSeverity

        # filter_queryset applies the request's filterset (supplier, capa_type, …)
        # on top of tenant scoping, so the cards match the filtered list.
        base_queryset = self.filter_queryset(
            super().get_queryset()
        ).prefetch_related('tasks', 'rca_records', 'verifications')
        capas = list(base_queryset)
        today = tenant_today(self.tenant)

        # Count by computed status
        by_status = {
            'OPEN': 0,
            'IN_PROGRESS': 0,
            'PENDING_VERIFICATION': 0,
            'CLOSED': 0,
            # A cancelled CAPA has its own bucket, so total == the sum.
            'CANCELLED': 0,
        }
        # Keyed by the stored severity, as the schema and the page read it.
        by_severity = {
            'CRITICAL': 0,
            'MAJOR': 0,
            'MINOR': 0,
        }
        overdue_count = 0

        for capa in capas:
            # Status counts
            computed_status = capa.computed_status
            if computed_status == CapaStatus.OPEN:
                by_status['OPEN'] += 1
            elif computed_status == CapaStatus.IN_PROGRESS:
                by_status['IN_PROGRESS'] += 1
            elif computed_status == CapaStatus.PENDING_VERIFICATION:
                by_status['PENDING_VERIFICATION'] += 1
            elif computed_status == CapaStatus.CLOSED:
                by_status['CLOSED'] += 1
            elif computed_status == CapaStatus.CANCELLED:
                by_status['CANCELLED'] += 1

            # Severity counts (ALL CAPAs, not just non-closed)
            severity = capa.severity
            if severity in by_severity:
                by_severity[severity] += 1

            # Overdue count (only for non-closed with due date)
            if capa.is_open and capa.due_date and capa.due_date < today:
                overdue_count += 1

        return Response({
            'total': len(capas),
            'by_status': by_status,
            'by_severity': by_severity,
            'overdue': overdue_count,
        })

    # many=True is right here, unlike the select/available actions: this one
    # calls get_paginated_response, so the envelope is real. Undeclared,
    # spectacular inferred a single CAPA and the client rejected every response.
    @extend_schema(responses={200: CAPASerializer(many=True)})
    @action(detail=False, methods=['get'], url_path='my-assigned', permission_classes=[IsAuthenticated, TenantAccessPermission])
    def my_assigned(self, request):
        """Get all CAPAs assigned to current user"""
        user = request.user
        assigned_capas = self.qs_for_user(CAPA).open().filter(assigned_to=user)   # open: not closed or cancelled

        page = self.paginate_queryset(assigned_capas)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(assigned_capas, many=True)
        return Response(serializer.data)

    # No body. Without request=None the inferred schema is CAPA, which the
    # generated client then requires and rejects the call against.
    #
    # Same story on the way back: this returns an ApprovalRequest, not a CAPA.
    # Undeclared, the client rejected the response after the approval request
    # had been created, so a retry would raise a second one.
    @extend_schema(
        request=None,
        responses={201: ApprovalRequestSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='request-approval')
    def request_approval(self, request, pk=None):
        """Manually request approval for CAPA (typically for Critical/Major severity)"""
        capa = self.get_object()

        try:
            approval_request = capa.request_approval(request.user)
            from Tracker.serializers.core import ApprovalRequestSerializer
            return Response(
                ApprovalRequestSerializer(approval_request, context={'request': request}).data,
                status=status.HTTP_201_CREATED
            )
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            return Response(
                {"error": f"Failed to request approval: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


@extend_schema_view(
    list=extend_schema(
        description="List CAPA tasks with filtering",
        parameters=[
            OpenApiParameter(name='capa', description='Filter by CAPA UUID', required=False, type=str),
            OpenApiParameter(name='assigned_to', description='Filter by assigned user ID', required=False, type=int),
            OpenApiParameter(name='overdue', description='Show only overdue tasks', required=False, type=bool),
        ]
    ),
    create=extend_schema(description="Create a new CAPA task"),
    retrieve=extend_schema(description="Retrieve a specific CAPA task"),
    update=extend_schema(description="Update a CAPA task"),
    partial_update=extend_schema(description="Partially update a CAPA task"),
    destroy=extend_schema(description="Soft delete a CAPA task")
)
class CapaTasksViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing CAPA tasks.

    Individual action items within a CAPA workflow, with assignment tracking,
    due dates, and completion verification.
    """
    queryset = CapaTasks.unscoped.all()
    serializer_class = CapaTasksSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['capa', 'status', 'task_type', 'assigned_to', 'completion_mode']
    search_fields = ['task_number', 'description', 'completion_notes']
    ordering_fields = ['due_date', 'completed_at', 'task_number']
    ordering = ['due_date']
    pagination_class = LimitOffsetPagination

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return CapaTasks.objects.none()

        # Apply tenant scoping first, then user filtering
        queryset = super().get_queryset()
        queryset = queryset.select_related(
            'capa', 'assigned_to', 'completed_by'
        ).prefetch_related('assignees')

        # Filter for overdue tasks if requested
        overdue = self.request.query_params.get('overdue', '').lower() == 'true'
        if overdue:
            # Still to do (open_capa_tasks: not completed or cancelled, on an open CAPA),
            # with a due date that has passed.
            from Tracker.services.qms.capa import open_capa_tasks
            queryset = open_capa_tasks(queryset).filter(
                due_date__isnull=False,
                due_date__lt=tenant_today(self.tenant),
            )

        return queryset

    def perform_create(self, serializer):
        """Create task - task_number auto-generated by CapaTasks.save()"""
        capa = serializer.validated_data.get('capa')
        # Ensure tenant is set for proper sequence generation
        serializer.save(tenant=capa.tenant if capa else None)

    @extend_schema(
        # Undeclared, the body fell back to CapaTasksRequest, which demands
        # capa / task_type / description -- the whole task row. The generated
        # client rejected the real `{completion_notes}` payload client-side, so
        # "Mark Complete" was dead in both the Inbox and the CAPA Tasks tab and
        # no request was ever sent. Both call sites had cast the mismatch away.
        request=inline_serializer(
            name='CapaTaskCompleteRequest',
            fields={
                'completion_notes': serializers.CharField(
                    required=False, allow_blank=True,
                ),
                # Required only when the task sets requires_signature; the
                # model enforces that, so they stay optional here.
                'signature_data': serializers.CharField(required=False, allow_blank=True),
                'password': serializers.CharField(required=False, allow_blank=True),
            },
        ),
        responses={200: CapaTasksSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='complete')
    def complete_task(self, request, pk=None):
        """Mark task as complete

        If task.requires_signature is True, signature_data and password are required.
        """
        task = self.get_object()

        completion_notes = request.data.get('completion_notes')
        signature_data = request.data.get('signature_data')
        password = request.data.get('password')

        try:
            task.mark_completed(
                user=request.user,
                notes=completion_notes,
                signature_data=signature_data,
                password=password
            )
            return Response(CapaTasksSerializer(task).data)

        except ValueError as e:
            return Response(
                {'detail': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            return Response(
                {'detail': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )

    @extend_schema(
        description="Get all tasks assigned to current user",
        responses={200: CapaTasksSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='my-tasks', permission_classes=[IsAuthenticated, TenantAccessPermission])
    def my_tasks(self, request):
        """Get all tasks assigned to current user"""
        user = request.user
        from Tracker.services.qms.capa import open_capa_tasks
        my_tasks = open_capa_tasks(self.qs_for_user(CapaTasks)).filter(assigned_to=user)

        page = self.paginate_queryset(my_tasks)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(my_tasks, many=True)
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        description="List RCA records with filtering",
        parameters=[
            OpenApiParameter(name='capa', description='Filter by CAPA UUID', required=False, type=str),
        ]
    ),
    create=extend_schema(description="Create a new RCA record"),
    retrieve=extend_schema(description="Retrieve a specific RCA record"),
    update=extend_schema(description="Update an RCA record"),
    partial_update=extend_schema(description="Partially update an RCA record"),
    destroy=extend_schema(description="Soft delete an RCA record")
)
class RcaRecordViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing Root Cause Analysis records.

    Tracks RCA methodology (5 Whys, Fishbone, etc.) and findings for CAPAs.
    """
    queryset = RcaRecord.unscoped.all()
    serializer_class = RcaRecordSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['capa', 'rca_method', 'rca_review_status', 'conducted_by', 'root_cause_verified_by']
    ordering_fields = ['conducted_date', 'root_cause_verified_at']
    ordering = ['-conducted_date']
    action_permissions = {
        'approve_rca': ['review_rca'],
    }

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return RcaRecord.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs.select_related(
            'capa', 'conducted_by', 'root_cause_verified_by'
        ).prefetch_related('root_causes', 'five_whys', 'fishbone')

    def perform_create(self, serializer):
        # The self-verification guard (services/qms/rca.verify_root_cause) keys on
        # conducted_by, and no create path set it: every RCA made in the UI had a
        # null author, so its author could verify it unchallenged. The author is
        # whoever records it unless the caller names the conductor.
        if not serializer.validated_data.get('conducted_by'):
            serializer.validated_data['conducted_by'] = self.request.user
        super().perform_create(serializer)

    @extend_schema(
        request=None,
        responses={200: RcaRecordSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='submit-for-review')
    def submit_for_review(self, request, pk=None):
        """Ask for the RCA to be reviewed: its review status becomes REQUIRED, and
        approving it (review_rca) completes the review."""
        from django.core.exceptions import ValidationError as DjangoValidationError
        from Tracker.services.qms.rca import request_rca_review
        try:
            rca = request_rca_review(self.get_object())
        except DjangoValidationError as e:
            return Response({'detail': '; '.join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(RcaRecordSerializer(rca).data)

    @extend_schema(
        request=inline_serializer(name="RcaApproveInput", fields={
            "verification_notes": serializers.CharField(
                required=False, allow_blank=True,
                help_text=("Justification, required (10+ characters) when the RCA's "
                           "conductor approves it and the CAPA allows self-verification.")),
        }),
        responses={200: RcaRecordSerializer, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'], url_path='approve')
    def approve_rca(self, request, pk=None):
        """Approve RCA record — verifies its root cause, under the independence rule:
        the conductor can't approve their own RCA unless the CAPA allows it."""
        # `review_rca` perm enforced declaratively via action_permissions on the viewset.
        from Tracker.services.qms.rca import approve_rca as approve_rca_service

        rca = self.get_object()
        try:
            approve_rca_service(rca, request.user,
                                verification_notes=request.data.get('verification_notes'))
            return Response(RcaRecordSerializer(rca).data)
        except Exception as e:
            # The service raises Django's ValidationError, whose str() is its list repr.
            return Response(
                {'detail': '; '.join(e.messages) if getattr(e, 'messages', None) else str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )


@extend_schema_view(
    list=extend_schema(
        description="List CAPA verifications with filtering",
        parameters=[
            OpenApiParameter(name='capa', description='Filter by CAPA UUID', required=False, type=str),
        ]
    ),
    create=extend_schema(description="Create a new CAPA verification"),
    retrieve=extend_schema(description="Retrieve a specific CAPA verification"),
    update=extend_schema(description="Update a CAPA verification"),
    partial_update=extend_schema(description="Partially update a CAPA verification"),
    destroy=extend_schema(description="Soft delete a CAPA verification")
)
class CapaVerificationViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin,
                              SecondPersonMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing CAPA verifications.

    Tracks verification of CAPA effectiveness with findings and evidence.

    Two stages: the *plan* (method + success criteria) is normal CRUD; the
    *outcome* (recording effectiveness) is the authorized act and goes through
    the co-signable `verify` action — which runs the self-verification SoD check
    and closes/reopens the CAPA. The outcome fields are read-only on the
    serializer, so a bare PATCH can neither record the outcome nor bypass the gate.
    """
    queryset = CapaVerification.unscoped.all()
    serializer_class = CapaVerificationSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['capa', 'effectiveness_result', 'verified_by']
    ordering_fields = ['verification_date']
    ordering = ['-verification_date']

    # Recording effectiveness is gated by `verify_capa` and co-signable: a verifier
    # who lacks the perm can commit when an authorized colleague supplies
    # cosign_email / cosign_password. `_resolve_signer` verifies and attributes.
    crud_exempt_actions = {'verify'}
    cosign_actions = {'verify': 'verify_capa'}

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return CapaVerification.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs.select_related(
            'capa', 'verified_by'
        )

    def _resolve_signer(self, request):
        """Who is verifying effectiveness — the caller, or a cosigner? Mirrors the
        disposition/FPI pattern: a `verify_capa` holder verifies directly; otherwise
        an authorized colleague authenticates inline. The returned signer is passed
        to the service, so `verified_by` and the self-verification check follow the
        actual verifier, not merely whoever is logged in."""
        if request.user.has_tenant_perm('verify_capa'):
            return request.user, None

        cosigner, err = self.verify_second_person(
            request,
            permission='verify_capa',
            throttle_prefix='capa_verify_fail',
            code_prefix='cosign',
            email_field='cosign_email',
            password_field='cosign_password',
            messages={
                'auth_failed': 'CAPA verification failed - check the email and password.',
                'self': 'The person verifying effectiveness must be different from the '
                        'person logged in.',
                'not_permitted': 'That user is not authorized to verify CAPA effectiveness.',
            },
        )
        if err is not None:
            return None, self.second_person_error_response(err)
        if cosigner is None:
            return None, Response(
                {'detail': 'CAPA effectiveness verification must be authorized. Ask someone '
                           'with verification authority to co-sign.',
                 'code': 'cosign_required'},
                status=status.HTTP_403_FORBIDDEN)
        return cosigner, None

    @extend_schema(
        description="Record the effectiveness verification outcome. Closes the CAPA on "
                    "CONFIRMED, or reopens it and spawns a follow-up on NOT_EFFECTIVE. "
                    "Gated by verify_capa, co-signable.",
        request={"application/json": {"type": "object", "properties": {
            "effectiveness_result": {"type": "string", "enum": ["CONFIRMED", "NOT_EFFECTIVE"]},
            "notes": {"type": "string", "description": "Findings / justification. Required (>=10 chars) for self-verification."},
            "verification_date": {"type": "string", "format": "date", "description": "When the verification was done (may be earlier than today; not in the future, not before the CAPA opened). Today when omitted."},
            "cosign_email": {"type": "string", "description": "Email of an authorized verifier co-signing (when the caller lacks verify_capa)"},
            "cosign_password": {"type": "string", "description": "That person's password. Verified inline; they are never logged in, and the verification is attributed to them."},
        }, "required": ["effectiveness_result"]}},
        responses={200: dict},
    )
    @action(detail=True, methods=['post'], url_path='verify')
    def verify(self, request, pk=None):
        """Record the effectiveness outcome via the service (which closes/reopens
        the CAPA and enforces the self-verification SoD rule), attributed to the
        resolved signer. The outcome is not writable via PATCH."""
        from django.core.exceptions import ValidationError as DjangoValidationError
        from Tracker.services.qms.capa import verify_capa_effectiveness
        verification = self.get_object()

        result = request.data.get('effectiveness_result')
        if result not in ('CONFIRMED', 'NOT_EFFECTIVE'):
            return Response(
                {'detail': "effectiveness_result must be CONFIRMED or NOT_EFFECTIVE.",
                 'code': 'verify_result_required'},
                status=status.HTTP_400_BAD_REQUEST)

        verification_date = None
        raw_date = request.data.get('verification_date')
        if raw_date:
            from django.utils.dateparse import parse_date
            try:
                verification_date = parse_date(str(raw_date))
            except ValueError:
                verification_date = None
            if verification_date is None:
                return Response({'detail': "verification_date must be a date (YYYY-MM-DD).",
                                 'code': 'verify_invalid'}, status=status.HTTP_400_BAD_REQUEST)

        signer, err_response = self._resolve_signer(request)
        if err_response is not None:
            return err_response

        try:
            verify_capa_effectiveness(
                verification, signer, result == 'CONFIRMED', request.data.get('notes', ''),
                verification_date=verification_date,
            )
        except DjangoValidationError as e:
            return Response({'detail': '; '.join(e.messages), 'code': 'verify_invalid'},
                            status=status.HTTP_400_BAD_REQUEST)

        return Response(self.get_serializer(verification).data)


# ===== RCA DETAIL VIEWSETS (FiveWhys & Fishbone) =====

@extend_schema_view(
    list=extend_schema(
        description="List 5 Whys analyses with filtering",
        parameters=[
            OpenApiParameter(name='rca_record', description='Filter by RCA record UUID', required=False, type=str),
        ]
    ),
    create=extend_schema(description="Create a new 5 Whys analysis"),
    retrieve=extend_schema(description="Retrieve a specific 5 Whys analysis"),
    update=extend_schema(description="Update a 5 Whys analysis"),
    partial_update=extend_schema(description="Partially update a 5 Whys analysis"),
    destroy=extend_schema(description="Delete a 5 Whys analysis")
)
class FiveWhysViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing 5 Whys root cause analyses.

    The 5 Whys is an iterative interrogative technique used to explore
    the cause-and-effect relationships underlying a particular problem.
    """
    queryset = FiveWhys.unscoped.all()
    serializer_class = FiveWhysSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['rca_record']
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-created_at']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return FiveWhys.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs.select_related(
            'rca_record', 'rca_record__capa'
        )


@extend_schema_view(
    list=extend_schema(
        description="List Fishbone diagrams with filtering",
        parameters=[
            OpenApiParameter(name='rca_record', description='Filter by RCA record UUID', required=False, type=str),
        ]
    ),
    create=extend_schema(description="Create a new Fishbone diagram"),
    retrieve=extend_schema(description="Retrieve a specific Fishbone diagram"),
    update=extend_schema(description="Update a Fishbone diagram"),
    partial_update=extend_schema(description="Partially update a Fishbone diagram"),
    destroy=extend_schema(description="Delete a Fishbone diagram")
)
class FishboneViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing Fishbone (Ishikawa) diagrams.

    The Fishbone diagram organizes potential causes into 6M categories:
    Man, Machine, Material, Method, Measurement, and Environment.
    """
    queryset = Fishbone.unscoped.all()
    serializer_class = FishboneSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['rca_record']
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-created_at']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Fishbone.objects.none()

        # Apply tenant scoping first, then user filtering
        qs = super().get_queryset()
        return qs.select_related(
            'rca_record', 'rca_record__capa'
        )


# ===== 3D MODEL VIEWSETS =====

@extend_schema_view(
    create=extend_schema(request={'multipart/form-data': ThreeDModelSerializer}),
    update=extend_schema(request={'multipart/form-data': ThreeDModelSerializer}),
    partial_update=extend_schema(request={'multipart/form-data': ThreeDModelSerializer}),
    list=extend_schema(
        description="List 3D models with filtering and search capabilities",
        parameters=[
            OpenApiParameter(name='part', description='Filter by part UUID', required=False, type=str),
            OpenApiParameter(name='process', description='Filter by process UUID', required=False, type=str),
            OpenApiParameter(name='file_type', description='Filter by file type (e.g., glb, gltf)', required=False,
                             type=str),
            OpenApiParameter(name='ordering', description='Order by field (prepend "-" for descending)', required=False,
                             type=str),
        ]
    )
)
class ThreeDModelViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """ViewSet for managing 3D model files for quality visualization"""
    queryset = ThreeDModel.unscoped.all()
    serializer_class = ThreeDModelSerializer
    parser_classes = [parsers.MultiPartParser, parsers.FormParser, parsers.JSONParser]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, OrderingFilter]
    filterset_fields = {
        'part_type': ['exact'],
        'step': ['exact'],
        'file_type': ['exact', 'icontains'],
        'uploaded_at': ['gte', 'lte', 'exact'],
    }
    search_fields = ['name', 'file_type', 'part_type__name', 'step__step_name']
    ordering_fields = ['uploaded_at', 'name', 'file_type']
    ordering = ['name']

    def get_queryset(self):
        """Apply tenant scoping first, then SecureModel filtering for user-specific access"""
        if getattr(self, 'swagger_fake_view', False):
            return ThreeDModel.objects.none()
        qs = super().get_queryset()
        # Current versions only when listing: a replaced file left the old version
        # listed and pickable. Not on by-id fetches — annotations point at the version
        # they were made on (as WorkCenterViewSet does).
        if self.action == 'list':
            qs = qs.filter(is_current_version=True)
        return qs.select_related('part_type', 'step')



# ===== HEATMAP ANNOTATION VIEWSETS =====

@extend_schema_view(
    list=extend_schema(
        description="List heatmap annotations with filtering and search capabilities",
        parameters=[
            OpenApiParameter(name='model', description='Filter by 3D model UUID', required=False, type=str),
            OpenApiParameter(name='part', description='Filter by part UUID', required=False, type=str),
            OpenApiParameter(name='defect_type', description='Filter by defect type', required=False, type=str),
            OpenApiParameter(name='ordering', description='Order by field (prepend "-" for descending)', required=False,
                             type=str),
        ]
    ),
    create=extend_schema(description="Create a new heatmap annotation on a 3D model"),
    retrieve=extend_schema(description="Retrieve a specific heatmap annotation"),
    update=extend_schema(description="Update a heatmap annotation"),
    partial_update=extend_schema(description="Partially update a heatmap annotation"),
    destroy=extend_schema(description="Soft delete a heatmap annotation")
)
class HeatMapAnnotationsViewSet(TenantScopedMixin, ListMetadataMixin, DataExportMixin, viewsets.ModelViewSet):
    """ViewSet for managing heatmap annotations on 3D models for quality inspection"""
    queryset = HeatMapAnnotations.unscoped.all()
    serializer_class = HeatMapAnnotationsSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, OrderingFilter]
    filterset_fields = {
        'model': ['exact'],
        'part': ['exact'],
        'defect_type': ['exact', 'icontains'],
        'severity': ['exact'],
        'created_by': ['exact'],
        'created_at': ['gte', 'lte', 'exact'],
        'updated_at': ['gte', 'lte'],
        'measurement_value': ['gte', 'lte', 'exact'],
        'part__work_order': ['exact'],
        'model__file_type': ['exact'],
    }
    search_fields = ['notes', 'defect_type', 'part__ERP_id', 'model__name']
    ordering_fields = ['created_at', 'updated_at', 'severity', 'measurement_value']
    ordering = ['-created_at']

    def get_queryset(self):
        """Apply tenant scoping first, then SecureModel filtering for user-specific access"""
        if getattr(self, 'swagger_fake_view', False):
            return HeatMapAnnotations.objects.none()
        qs = super().get_queryset()
        return qs.select_related('model', 'part', 'created_by')

    def perform_destroy(self, instance):
        from rest_framework.exceptions import PermissionDenied
        from Tracker.services.qms.annotations import can_delete
        if not can_delete(instance, self.request.user):
            raise PermissionDenied(
                "This annotation is on a finished inspection record, so it is inspection "
                "evidence. Only the quality team can delete it.")
        super().perform_destroy(instance)

    def perform_update(self, serializer):
        # Judged on the annotation as it stands, before the edit: relinking it to a
        # draft report would otherwise make it look like a draft.
        from rest_framework.exceptions import PermissionDenied
        from Tracker.services.qms.annotations import can_change
        if not can_change(serializer.instance, self.request.user):
            raise PermissionDenied(
                "This annotation is on a finished inspection record, so it is inspection "
                "evidence. Only the quality team can change it.")
        super().perform_update(serializer)

    @extend_schema(
        parameters=[
            OpenApiParameter(name='model', type=str, description='Filter by 3D model UUID'),
            OpenApiParameter(name='part', type=str, description='Filter by part UUID'),
            OpenApiParameter(name='part__work_order', type=str, description='Filter by work order UUID'),
            OpenApiParameter(name='created_at__gte', type=str, description='Filter by created date (start)'),
            OpenApiParameter(name='created_at__lte', type=str, description='Filter by created date (end)'),
        ],
        responses={
            200: inline_serializer(
                name='HeatMapFacetsResponse',
                fields={
                    'defect_types': serializers.ListSerializer(child=inline_serializer(
                        name='DefectTypeFacet',
                        fields={
                            'value': serializers.CharField(),
                            'count': serializers.IntegerField(),
                        }
                    )),
                    'severities': serializers.ListSerializer(child=inline_serializer(
                        name='SeverityFacet',
                        fields={
                            'value': serializers.CharField(),
                            'count': serializers.IntegerField(),
                        }
                    )),
                    'total_count': serializers.IntegerField(),
                }
            )
        }
    )
    @action(detail=False, methods=['get'])
    def facets(self, request):
        """
        Returns aggregated facet counts for defect_type and severity.
        Accepts the same filter parameters as the list endpoint for efficient filtering.
        """
        queryset = self.get_queryset()

        # Apply filters manually (same as filterset_fields)
        model_id = request.query_params.get('model')
        part_id = request.query_params.get('part')
        work_order_id = request.query_params.get('part__work_order')
        created_gte = request.query_params.get('created_at__gte')
        created_lte = request.query_params.get('created_at__lte')

        if model_id:
            queryset = queryset.filter(model_id=model_id)
        if part_id:
            queryset = queryset.filter(part_id=part_id)
        if work_order_id:
            queryset = queryset.filter(part__work_order_id=work_order_id)
        if created_gte:
            queryset = queryset.filter(created_at__gte=created_gte)
        if created_lte:
            queryset = queryset.filter(created_at__lte=created_lte)

        # Aggregate defect types
        defect_types = list(
            queryset.exclude(defect_type__isnull=True)
            .exclude(defect_type='')
            .values('defect_type')
            .annotate(count=models.Count('id'))
            .order_by('-count')
        )

        # Aggregate severities
        severities = list(
            queryset.exclude(severity__isnull=True)
            .exclude(severity='')
            .values('severity')
            .annotate(count=models.Count('id'))
            .order_by('-count')
        )

        return Response({
            'defect_types': [{'value': d['defect_type'], 'count': d['count']} for d in defect_types],
            'severities': [{'value': s['severity'], 'count': s['count']} for s in severities],
            'total_count': queryset.count(),
        })


# ===== STEP OVERRIDE VIEWSETS =====

@extend_schema_view(
    list=extend_schema(
        description="List step override requests with filtering",
        parameters=[
            OpenApiParameter(name='step_execution', description='Filter by step execution UUID', required=False, type=str),
        ]
    ),
    retrieve=extend_schema(description="Retrieve a specific step override request"),
)
class StepOverrideViewSet(TenantScopedMixin, ListMetadataMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing step override requests.

    Overrides allow bypassing step advancement blocks with approval workflow.
    Supports rollback requests, measurement failures, QA signoff bypasses, etc.
    """
    from Tracker.models import StepOverride
    queryset = StepOverride.unscoped.all()
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['status', 'block_type', 'step_execution']
    ordering_fields = ['requested_at', 'approved_at', 'expires_at']
    ordering = ['-requested_at']
    # Deciding needs approve_stepoverride (the SoD approve tier), not just
    # POST's add_stepoverride; the service refuses self-approval.
    action_permissions = {'approve': ['approve_stepoverride'], 'reject': ['approve_stepoverride']}
    crud_exempt_actions = {'approve', 'reject'}
    # A request is raised, then decided through approve/reject — not edited.
    http_method_names = ['get', 'post', 'head', 'options']

    def perform_create(self, serializer):
        from rest_framework.exceptions import ValidationError
        from Tracker.services.mes.step_override import validate_bypass_request
        try:
            validate_bypass_request(serializer.validated_data['step_execution'],
                                    serializer.validated_data['block_type'])
        except ValueError as e:
            raise ValidationError({'detail': str(e)})
        serializer.save(requested_by=self.request.user)

    def get_serializer_class(self):
        # Import here to avoid circular import
        from Tracker.serializers.qms import StepOverrideSerializer
        return StepOverrideSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            from Tracker.models import StepOverride
            return StepOverride.objects.none()

        # Call super() to apply tenant scoping from TenantScopedMixin
        return super().get_queryset().select_related(
            'step_execution', 'step_execution__part', 'step_execution__step',
            'requested_by', 'approved_by'
        )

    @extend_schema(
        description="Approve an override request",
        request={"application/json": {"type": "object", "properties": {
            "expiry_hours": {"type": "integer", "description": "Hours until override expires (optional, uses step default)"},
            "decision_outcome": {"type": "string", "enum": ["PASS", "FAIL"],
                                 "description": "At a decision step on an inspection: the route the "
                                                "unit takes. Left out, it waits for an inspection."},
        }}},
        responses={200: dict}
    )
    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Approve a pending override request."""
        from Tracker.services.mes.step_override import approve_step_override

        override = self.get_object()
        expiry_hours = request.data.get('expiry_hours')

        try:
            approve_step_override(override, request.user, expiry_hours=expiry_hours,
                                  decision_outcome=request.data.get('decision_outcome'))
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "detail": "Override approved",
            "id": str(override.id),
            "expires_at": override.expires_at.isoformat(),
        })

    @extend_schema(
        description="Reject an override request",
        request={"application/json": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "Reason for rejection"}
        }}},
        responses={200: dict}
    )
    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        """Reject a pending override request."""
        from Tracker.services.mes.step_override import reject_step_override

        override = self.get_object()
        reason = request.data.get('reason', '')

        try:
            reject_step_override(override, request.user, reason=reason)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "detail": "Override rejected",
            "id": str(override.id),
        })

    @extend_schema(
        description="List pending override requests that need approval",
        responses={200: dict}
    )
    @action(detail=False, methods=['get'])
    def pending(self, request):
        """Get all pending override requests."""
        from Tracker.models import OverrideStatus
        queryset = self.get_queryset().filter(status=OverrideStatus.PENDING)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)


# ===== FPI (FIRST PIECE INSPECTION) VIEWSETS =====

def _buy_off_blockers(fpi, se, piece) -> list[str]:
    """What still holds one piece of a first piece at its step, less the first-piece
    and QA sign-off blockers a buy-off itself clears (by code). Prefixed with the piece
    when the first piece has more than one."""
    from Tracker.services.mes.gates import GateCode, release_blockers
    from Tracker.services.mes.step_override import clear_bypassed
    left = [b for b in clear_bypassed(se, release_blockers(fpi.step, se, fpi.work_order))
            if b.code not in (GateCode.FIRST_PIECE, GateCode.QA_SIGNOFF)]
    multi = fpi.first_piece_parts.count() > 1
    return [f"{piece.ERP_id}: {b.message}" if multi else b.message for b in left]


@extend_schema_view(
    list=extend_schema(
        description="List FPI records with filtering",
        parameters=[
            OpenApiParameter(name='work_order', description='Filter by work order UUID', required=False, type=str),
            OpenApiParameter(name='step', description='Filter by step UUID', required=False, type=str),
            OpenApiParameter(name='shift_date', description='Filter by shift date (YYYY-MM-DD)', required=False, type=str),
        ]
    ),
    create=extend_schema(description="Create a new FPI record"),
    retrieve=extend_schema(description="Retrieve a specific FPI record"),
)
class FPIRecordViewSet(TenantScopedMixin, ListMetadataMixin, SecondPersonMixin,
                       mixins.CreateModelMixin, mixins.RetrieveModelMixin,
                       mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    ViewSet for managing First Piece Inspection (FPI) records.

    FPI ensures the first piece of a production run meets quality standards
    before batch production proceeds. Configurable per step via fpi_scope:
    - per_workorder: One FPI per work order per step
    - per_shift: One FPI per run of a shift per step
    - per_equipment: One FPI per equipment per step
    """
    from Tracker.models import FPIRecord
    queryset = FPIRecord.unscoped.all()
    # No update or destroy routes: a record changes only through its actions (pass /
    # fail / waive / void / a new first piece). DELETE archived one, and PATCH could set
    # `archived` — either lifted a waiver with no reason (B2, 2026-10-28). Nothing in
    # the product edits one.
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['work_order', 'step', 'status', 'part_type', 'equipment', 'shift', 'shift_date']
    ordering_fields = ['created_at', 'shift_date', 'inspected_at']
    ordering = ['-created_at']
    # Recording an FPI verdict does not *create* an FPI — the record already
    # exists, get_or_create made it. Demanding `add_fpirecord` (POST -> add) was
    # therefore wrong on its own terms, and it was also a second reason an
    # operator co-signing at their own station got a 403. Same reasoning as
    # ApprovalRequestViewSet.submit_response; see the crud_exempt_actions note
    # in Tracker/permissions.py.
    crud_exempt_actions = {
        'pass_inspection', 'fail_inspection', 'waive', 'acknowledge', 'void_pass', 'new_setup',
    }

    # Buy-off is an independent authority act requiring `sign_off_fpi`
    # (QA / lead / manager). Operators can still get-or-create (initiate).
    #
    # The three verdict actions live in `cosign_actions`, not
    # `action_permissions`, because they accept a **second person**: the
    # operator at the station may POST provided an authorized QA person
    # supplies `cosign_email` / `cosign_password`. `permissions.py` admits the
    # request when either the caller or a claimed cosigner could hold the perm;
    # `_resolve_signer` below does the actual verification and decides who the
    # verdict is attributed to.
    cosign_actions = {
        'pass_inspection': 'sign_off_fpi',
        'fail_inspection': 'sign_off_fpi',
        'waive': 'sign_off_fpi',
    }

    action_permissions = {
        # Acknowledging ("I'm on it") is a QA act, but it records no verdict and
        # attests to nothing — no co-signature path, so it stays a plain gate.
        'acknowledge': ['sign_off_fpi'],
        # Withdrawing a buy-off is the buy-off authority's act.
        'void_pass': ['sign_off_fpi'],
        # Declaring a new setup is the operator's: whoever records work at the step.
        'new_setup': ['add_substepcompletion'],
    }

    def get_serializer_class(self):
        from Tracker.serializers.qms import FPIRecordSerializer
        return FPIRecordSerializer

    @extend_schema(responses={200: inline_serializer(name="MyFirstPiece", many=True, fields={
        "id": serializers.UUIDField(),
        "step_name": serializers.CharField(),
        "part_erp_id": serializers.CharField(allow_null=True),
        "status": serializers.CharField(),
        "sent_at": serializers.DateTimeField(),
        "acknowledged_by_name": serializers.CharField(allow_null=True),
        "decided_by_name": serializers.CharField(allow_null=True),
        "decided_at": serializers.DateTimeField(allow_null=True),
    })})
    @action(detail=False, methods=['get'], pagination_class=None)
    def mine(self, request):
        """First pieces from the signed-in operator's runs: open ones, and ones decided
        today — the operator home's sent → seen → verdict strip
        (services/mes/operator_day.my_first_pieces)."""
        from Tracker.services.mes.operator_day import my_first_pieces
        return Response(my_first_pieces(self.tenant, request.user))

    def _resolve_signer(self, request):
        """Who is attesting to this verdict — the caller, or a cosigner?

        Returns ``(signer, error_response)``. Exactly one is non-None.

        Two routes in:
          * the caller holds `sign_off_fpi` — QA signing from their own session,
            e.g. the pending-FPI panel on WO Control. No credentials needed.
          * the caller does not, but an authorized colleague authenticates
            inline with `cosign_email` / `cosign_password` — QA signing at the
            operator's station without displacing their session.

        The returned signer is what gets passed to the service, which makes
        attribution correct for free: `services.qms.fpi` takes the acting user
        explicitly, so `inspected_by`, the `QaApproval.qa_staff`, and the
        segregation-of-duties check all follow the *cosigner*, not whoever
        happened to be logged in.

        Credentials supplied mean a co-sign, even from a caller who holds the perm:
        an inspector who signed the first piece's substeps can't buy it off, so the
        dialog offers a colleague's co-sign — which this used to ignore, signing as
        the caller and refusing them on segregation of duties.
        """
        # A holder's own email in the fields is stray, not a co-sign (they sign directly).
        cosign_email = (request.data.get('cosign_email') or '').strip().lower()
        cosigning = bool(cosign_email) and cosign_email != (request.user.email or '').lower()
        if request.user.has_tenant_perm('sign_off_fpi') and not cosigning:
            return request.user, None

        cosigner, err = self.verify_second_person(
            request,
            permission='sign_off_fpi',
            throttle_prefix='fpi_cosign_fail',
            code_prefix='cosign',
            email_field='cosign_email',
            password_field='cosign_password',
            messages={
                'auth_failed': 'QA sign-off failed - check the email and password.',
                'self': 'The QA person signing off must be different from the '
                        'person logged in.',
                'not_permitted': 'That user is not authorized to sign off a '
                                 'First Piece Inspection.',
            },
        )
        if err is not None:
            return None, self.second_person_error_response(err)
        if cosigner is None:
            # No credentials supplied at all. `permissions.py` only lets a
            # caller without the permission this far when they claimed a
            # cosigner, so this is the belt-and-braces path.
            return None, Response(
                {'detail': 'A QA sign-off is required. Ask an authorized '
                           'inspector to co-sign.',
                 'code': 'cosign_required'},
                status=status.HTTP_403_FORBIDDEN)
        return cosigner, None

    @staticmethod
    def _cosign_note(signer, request, notes):
        """Record whose station a co-signed verdict was taken at.

        `inspected_by` is the cosigner, which is correct — they attested. But
        losing who was at the keyboard would lose real audit context, and a note
        line costs no migration. (The same fact is now also stored structurally
        via `_performed_by` → `FPIRecord.performed_by`; this note keeps it inline
        and human-readable in the audit trail.)
        """
        if signer.id == request.user.id:
            return notes
        who = request.user.get_full_name() or request.user.username
        stamp = f"Co-signed at {who}'s station."
        return f"{notes}\n{stamp}".strip() if notes else stamp

    @staticmethod
    def _cosign_signature(signer, request):
        """The co-signer's drawn signature, or None.

        Taken only on the co-sign path — by the time this is read `_resolve_signer`
        has verified their email and password, so the drawing accompanies a proven
        identity rather than standing in for one. A direct sign-off draws nothing.
        """
        if signer.id == request.user.id:
            return None
        data = request.data.get('cosign_signature') or ''
        return data if isinstance(data, str) and data.startswith('data:image/') else None

    @staticmethod
    def _performed_by(signer, request):
        """The operator at whose station a co-signature happened, or None.

        On a direct QA sign-off (signer is the caller) there is no separate
        station, so this is None and only `inspected_by` is recorded. On a
        co-sign the caller is the operator who fetched QA — that's the queryable
        `performed_by`, distinct from the attesting `inspected_by`.
        """
        return None if signer.id == request.user.id else request.user

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            from Tracker.models import FPIRecord
            return FPIRecord.objects.none()

        # Call super() to apply tenant scoping from TenantScopedMixin
        return super().get_queryset().select_related(
            'work_order', 'step', 'part_type', 'designated_part',
            'equipment', 'inspected_by', 'waived_by'
        )

    def _designate_first_piece(self, tenant, work_order, step):
        """The first piece is the part the FPI buy-off is made against.

        Defined as the first part to ENTER this step (earliest StepExecution),
        falling back to the lowest-ERP_id part at the step if none has started.
        Returns None if no parts are at the step yet.
        """
        from Tracker.models import StepExecution, Parts
        # Only parts CURRENTLY at this step are candidates — a part that entered
        # in the past and already advanced is not the first piece of this run.
        se = (
            StepExecution.objects.open().filter(
                tenant=tenant, step=step,
                part__work_order=work_order, part__step=step,
            )
            .select_related('part')
            .order_by('entered_at')
            .first()
        )
        if se is not None and se.part_id:
            return se.part
        return (
            Parts.objects.live().filter(tenant=tenant, work_order=work_order, step=step)
            .order_by('ERP_id')
            .first()
        )

    def _assurance(self, request, signer):
        """What the service needs to meet the step's authored assurance.

        `identity_verified` is True on the co-sign path: that person supplied email
        AND password, which proves identity more strongly than re-entering your own,
        so they are not asked for a password twice.
        """
        from Tracker.throttling import get_client_ip
        return {
            'password': request.data.get('password') or '',
            'ip_address': get_client_ip(request) or None,
            'identity_verified': signer.id != request.user.id,
        }

    @extend_schema(
        description="Mark FPI as passed",
        request={"application/json": {"type": "object", "properties": {
            "notes": {"type": "string", "description": "Optional inspection notes"},
            "password": {"type": "string", "description": "The signer's OWN password, when the step's author set its QA assurance to signature + password and they are signing from their own session. The co-sign path proves identity below instead and is not asked twice."},
            "cosign_email": {"type": "string", "description": "Email of an authorized QA person co-signing at this station (when the caller lacks sign_off_fpi)"},
            "cosign_password": {"type": "string", "description": "That person's password. Verified inline; they are never logged in, and the verdict is attributed to them."},
            "cosign_signature": {"type": "string", "description": "That person's drawn signature as a data URL (data:image/png;base64,…). Stored on the record once their password verifies."}
        }}},
        responses={200: dict}
    )
    @action(detail=True, methods=['post'], url_path='pass')
    def pass_inspection(self, request, pk=None):
        """Mark FPI as passed.

        Hard-gated on the first piece: the buy-off can only be recorded once the
        designated first piece has actually completed this step's inspection
        (its substep captures / measurements are done). The first piece's
        QualityReport is linked to the record so the buy-off references real
        inspection data rather than being a bare attestation. (Waive is the
        escape hatch when you legitimately need to skip FPI — it is not gated.)
        """
        fpi = self.get_object()
        from Tracker.models import FPIStatus, StepExecution, QualityReports

        if fpi.status != FPIStatus.PENDING:
            return Response(
                {"detail": f"Cannot pass FPI with status '{fpi.status}'"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Designate the first piece lazily if the record predates designation.
        if fpi.designated_part_id is None:
            designated = self._designate_first_piece(self.tenant, fpi.work_order, fpi.step)
            if designated is not None:
                fpi.designated_part = designated
        designated = fpi.designated_part
        if designated is None:
            return Response(
                {"detail": "No first piece has reached this step yet - nothing to inspect."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Hard gate: every piece of the first piece must have completed THIS step's
        # inspection — reusing the release gate without its first-piece and QA
        # sign-off blockers, both of which THIS pass clears. What's left says whether
        # each piece actually finished its substeps / measurements / sampling here.
        from Tracker.models import Parts
        from Tracker.services.qms.first_piece import first_piece_part_ids, pieces_missing
        # Bought off as a whole: all N pieces made, not the first of them.
        missing = pieces_missing(fpi)
        if missing:
            return Response(
                {"detail": f"The first piece is {missing} more piece{'s' if missing > 1 else ''} "
                           "short — each nest's piece is made before the buy-off."},
                status=status.HTTP_400_BAD_REQUEST)
        remaining = []
        for piece in Parts.objects.filter(id__in=first_piece_part_ids(fpi)).order_by('ERP_id'):  # tenant-safe: .objects auto-scopes
            se = StepExecution.get_current_execution(piece)
            if se is None or str(se.step_id) != str(fpi.step_id):
                return Response(
                    {"detail": f"First piece {piece.ERP_id} has not started this step's inspection yet."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            remaining += _buy_off_blockers(fpi, se, piece)
        if remaining:
            return Response(
                # The headline names no cause: the blockers ARE the causes. It used to
                # say "finish the step's captures first" whatever blocked — false when
                # the captures were done and the part was quarantined.
                {"detail": "The first piece can't be signed off yet.",
                 "blockers": remaining},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Link the first piece's QualityReport (latest finalized one for this
        # part at this step) so the buy-off references real inspection data.
        qr = (
            QualityReports.objects.live().filter(tenant=self.tenant, part=designated, step=fpi.step)
            .exclude(status="PENDING")
            .order_by('-created_at')
            .first()
        )
        if qr is not None:
            fpi.quality_report = qr
            if not qr.is_first_piece:
                qr.is_first_piece = True
                qr.save(update_fields=['is_first_piece'])

        signer, err_response = self._resolve_signer(request)
        if err_response is not None:
            return err_response

        notes = self._cosign_note(signer, request, request.data.get('notes', ''))
        # Model method persists status/result/inspected_* AND the designated_part
        # / quality_report we set above (it does a full save()).
        #
        # ValueError here is the segregation-of-duties refusal from
        # `_reject_self_signoff` — someone trying to buy off first-piece
        # substeps they signed themselves. It used to escape as a 500.
        try:
            fpi.pass_inspection(signer, notes, performed_by=self._performed_by(signer, request),
                                signature_data=self._cosign_signature(signer, request),
                                **self._assurance(request, signer))
        except ValueError as e:
            return Response({"detail": str(e), "code": "fpi_sod_violation"},
                            status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "detail": "FPI passed",
            "id": str(fpi.id),
            "status": fpi.status,
            "designated_part": str(designated.id),
            "quality_report": str(fpi.quality_report_id) if fpi.quality_report_id else None,
        })

    @extend_schema(
        description="Mark FPI as failed",
        request={"application/json": {"type": "object", "properties": {
            "notes": {"type": "string", "description": "Required failure notes"},
            "bad_parts": {"type": "array", "items": {"type": "string", "format": "uuid"},
                          "description": "The pieces that failed, for a first piece of more than one part. "
                                         "FAIL reports land on these only; the good ones release when the "
                                         "re-run passes."},
            "cosign_email": {"type": "string", "description": "Email of an authorized QA person co-signing at this station (when the caller lacks sign_off_fpi)"},
            "cosign_password": {"type": "string", "description": "That person's password. Verified inline; they are never logged in, and the verdict is attributed to them."},
            "cosign_signature": {"type": "string", "description": "That person's drawn signature as a data URL (data:image/png;base64,…). Stored on the record once their password verifies."}
        }}},
        responses={200: dict}
    )
    @action(detail=True, methods=['post'], url_path='fail')
    def fail_inspection(self, request, pk=None):
        """Mark FPI as failed."""
        fpi = self.get_object()
        from Tracker.models import FPIStatus

        if fpi.status != FPIStatus.PENDING:
            return Response(
                {"detail": f"Cannot fail FPI with status '{fpi.status}'"},
                status=status.HTTP_400_BAD_REQUEST
            )

        signer, err_response = self._resolve_signer(request)
        if err_response is not None:
            return err_response

        notes = self._cosign_note(signer, request, request.data.get('notes', ''))
        try:
            fpi.fail_inspection(signer, notes, performed_by=self._performed_by(signer, request),
                                signature_data=self._cosign_signature(signer, request),
                                bad_part_ids=request.data.get('bad_parts') or None)
        except ValueError as e:
            return Response({"detail": str(e), "code": "fpi_sod_violation"},
                            status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "detail": "FPI failed",
            "id": str(fpi.id),
            "status": fpi.status,
        })

    @extend_schema(
        description="Waive FPI requirement",
        request={"application/json": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "Required waive reason (min 10 chars)"},
            "password": {"type": "string", "description": "The signer's OWN password, when the step's author set its QA assurance to signature + password. A waive releases the step as surely as a pass does, so it meets the same bar."},
            "cosign_email": {"type": "string", "description": "Email of an authorized QA person co-signing at this station (when the caller lacks sign_off_fpi)"},
            "cosign_password": {"type": "string", "description": "That person's password. Verified inline; they are never logged in, and the verdict is attributed to them."},
            "cosign_signature": {"type": "string", "description": "That person's drawn signature as a data URL (data:image/png;base64,…). Stored on the record once their password verifies."}
        }}},
        responses={200: dict}
    )
    @action(detail=True, methods=['post'])
    def waive(self, request, pk=None):
        """Waive the FPI requirement."""
        fpi = self.get_object()
        from Tracker.models import FPIStatus

        if fpi.status != FPIStatus.PENDING:
            return Response(
                {"detail": f"Cannot waive FPI with status '{fpi.status}'"},
                status=status.HTTP_400_BAD_REQUEST
            )

        signer, err_response = self._resolve_signer(request)
        if err_response is not None:
            return err_response

        reason = request.data.get('reason', '')
        try:
            fpi.waive(signer, reason, performed_by=self._performed_by(signer, request),
                      signature_data=self._cosign_signature(signer, request),
                      **self._assurance(request, signer))
            if signer.id != request.user.id:
                # waive() doesn't take notes, so record the station separately.
                fpi.notes = self._cosign_note(signer, request, fpi.notes or '')
                fpi.save(update_fields=['notes', 'updated_at'])
            return Response({
                "detail": "FPI waived",
                "id": str(fpi.id),
                "status": fpi.status,
            })
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        description="Void a first-piece pass given in error, with a reason. The pass is "
                    "kept and marked voided, its step sign-off withdrawn, and a fresh pending "
                    "FPI opened: the run holds until the piece is re-inspected.",
        request=inline_serializer(name="VoidFpiPassInput",
                                  fields={"reason": serializers.CharField()}),
        responses={201: inline_serializer(name="VoidFpiPassResponse", fields={
            "id": serializers.UUIDField(), "status": serializers.CharField()})},
    )
    @action(detail=True, methods=['post'], url_path='void-pass')
    def void_pass(self, request, pk=None):
        """Void a pass given in error; returns the new pending FPI."""
        from Tracker.services.qms.fpi import void_fpi_pass
        try:
            fresh = void_fpi_pass(self.get_object(), request.user, request.data.get('reason', ''))
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"id": str(fresh.id), "status": fresh.status}, status=status.HTTP_201_CREATED)

    @extend_schema(
        description="Declare a new setup (tool change, offset, crash, repair…): the passed "
                    "or waived first piece standing in the context is superseded and its "
                    "step release withdrawn; the next start begins a new first piece.",
        request=inline_serializer(name="FpiNewSetupInput", fields={
            "work_order": serializers.UUIDField(),
            "step": serializers.UUIDField(),
            "part": serializers.UUIDField(required=False, allow_null=True,
                                          help_text="A part at the step, for its context (shift, machine)"),
            "equipment": serializers.UUIDField(required=False, allow_null=True,
                                               help_text="Per Equipment: the machine set up again"),
            "reason_code": serializers.ChoiceField(
                choices=['TOOL_CHANGE', 'OFFSET', 'CRASH', 'REPAIR', 'OTHER']),
            "reason": serializers.CharField(required=False, allow_blank=True),
        }),
        responses={200: inline_serializer(name="FpiNewSetupResponse", fields={
            "superseded_fpi_id": serializers.UUIDField(), "status": serializers.CharField()})},
    )
    @action(detail=False, methods=['post'], url_path='new-setup')
    def new_setup(self, request):
        """Re-open a first piece: an operator's declared new setup."""
        from django.core.exceptions import ValidationError as DjangoValidationError
        from Tracker.models import Equipments, Parts, Steps, WorkOrder
        from Tracker.services.qms.first_piece import declare_new_setup
        work_order = WorkOrder.objects.filter(tenant=self.tenant, id=request.data.get('work_order')).first()
        step = Steps.objects.filter(tenant=self.tenant, id=request.data.get('step')).first()
        if work_order is None or step is None:
            return Response({"detail": "work_order and step are required"},
                            status=status.HTTP_400_BAD_REQUEST)
        part = (Parts.objects.filter(tenant=self.tenant, id=request.data['part']).first()
                if request.data.get('part') else None)
        equipment = (Equipments.objects.filter(tenant=self.tenant, id=request.data['equipment']).first()
                     if request.data.get('equipment') else None)
        try:
            superseded = declare_new_setup(
                step=step, work_order=work_order, user=request.user,
                reason_code=request.data.get('reason_code', ''), reason=request.data.get('reason', ''),
                part=part, equipment=equipment)
        except DjangoValidationError as e:
            return Response({"detail": '; '.join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"superseded_fpi_id": str(superseded.id), "status": superseded.status})

    @extend_schema(
        description="Acknowledge a pending FPI (QA is on it). Idempotent - the "
                    "first acknowledgment wins; the operator surface shows 'Seen by X'.",
        request=None,
        responses={200: dict}
    )
    @action(detail=True, methods=['post'])
    def acknowledge(self, request, pk=None):
        """QA acknowledges the pending first-piece request."""
        fpi = self.get_object()
        from Tracker.services.qms.fpi import acknowledge_fpi
        try:
            acknowledge_fpi(fpi, request.user)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            "detail": "FPI acknowledged",
            "id": str(fpi.id),
            "acknowledged_by": fpi.acknowledged_by.username if fpi.acknowledged_by_id else None,
            "acknowledged_at": fpi.acknowledged_at,
        })

    @extend_schema(
        description="Get or create FPI record for work order/step combination",
        request={"application/json": {"type": "object", "properties": {
            "work_order": {"type": "string", "format": "uuid"},
            "step": {"type": "string", "format": "uuid"},
            "equipment": {"type": "string", "format": "uuid", "description": "Required for per_equipment scope"},
            "shift": {"type": "string", "format": "uuid",
                      "description": "Per Shift: the shift the first piece is for (with shift_date). "
                                     "Omitted, the shift running now is used."},
            "shift_date": {"type": "string", "format": "date",
                           "description": "Per Shift: the date the shift started (with shift)"},
            "for_waiver": {"type": "boolean",
                           "description": "Open the first piece with no part, to waive it before any part "
                                          "is made (qualified fixtures). Needs sign_off_fpi."},
        }}},
        responses={
            # Same body either way -- `created` is the discriminator, the status
            # code just mirrors it. 201 was undeclared, so a client had no
            # schema for the half of this endpoint that actually creates.
            200: inline_serializer(
                name="FPIGetOrCreateExisting",
                fields={
                    "created": serializers.BooleanField(),
                    "fpi": FPIRecordSerializer(),
                },
            ),
            201: inline_serializer(
                name="FPIGetOrCreateCreated",
                fields={
                    "created": serializers.BooleanField(),
                    "fpi": FPIRecordSerializer(),
                },
            ),
            400: {"description": "work_order and step are required, or equipment missing for PER_EQUIPMENT scope"},
            404: {"description": "Work order, step, or equipment not found in this tenant"},
        }
    )
    @action(detail=False, methods=['post'], url_path='get-or-create')
    def get_or_create(self, request):
        """
        Get or create an FPI record based on step's fpi_scope configuration.

        Returns existing pending FPI if one exists for the scope, otherwise
        creates a new one.
        """
        from Tracker.models import FPIRecord, FPIStatus, WorkOrder, Steps, Equipments

        work_order_id = request.data.get('work_order')
        step_id = request.data.get('step')

        if not work_order_id or not step_id:
            return Response(
                {"detail": "work_order and step are required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Use tenant-scoped queries to prevent cross-tenant access
        tenant = self.tenant
        try:
            work_order = WorkOrder.objects.filter(tenant=tenant).get(id=work_order_id)
            step = Steps.objects.filter(tenant=tenant).get(id=step_id)
        except (WorkOrder.DoesNotExist, Steps.DoesNotExist) as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_404_NOT_FOUND
            )

        # The context the first piece is for comes from the step's scope (shift date,
        # or the machine — given, or the one the part runs on). services/qms/fpi.py.
        from Tracker.models import Parts
        from Tracker.services.qms.fpi import start_fpi
        part = equipment = None
        if request.data.get('part'):
            part = Parts.objects.filter(tenant=tenant, id=request.data['part']).first()
            if part is None:
                return Response({"detail": "Part not found"}, status=status.HTTP_404_NOT_FOUND)
        if request.data.get('equipment'):
            equipment = Equipments.objects.filter(tenant=tenant, id=request.data['equipment']).first()
            if equipment is None:
                return Response({"detail": "Equipment not found"}, status=status.HTTP_404_NOT_FOUND)
        from django.utils.dateparse import parse_date
        shift_date = None
        if request.data.get('shift_date'):
            shift_date = parse_date(str(request.data['shift_date']))
            if shift_date is None:
                return Response({"detail": "shift_date must be YYYY-MM-DD"},
                                status=status.HTTP_400_BAD_REQUEST)
        shift = None
        if request.data.get('shift'):
            from Tracker.models import Shift
            shift = Shift.objects.filter(tenant=tenant, id=request.data['shift']).first()
            if shift is None:
                return Response({"detail": "Shift not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            # A first piece may be waived before any part is made (qualified fixtures):
            # `for_waiver` opens the record with no part. Only a buy-off authority may.
            for_waiver = str(request.data.get('for_waiver', '')).lower() in ('1', 'true', 'yes')
            if for_waiver and not request.user.has_tenant_perm('sign_off_fpi'):
                return Response({"detail": "Only someone who can sign off a first piece can waive one.",
                                 "code": "fpi_refused"}, status=status.HTTP_403_FORBIDDEN)
            fpi, created = start_fpi(work_order, step, request.user, part=part,
                                     equipment=equipment, shift=shift, shift_date=shift_date,
                                     for_waiver=for_waiver)
        except ValueError as e:
            message = str(e)
            code = "fpi_no_first_piece" if message.startswith("No part has reached") else "fpi_refused"
            return Response({"detail": message, "code": code}, status=status.HTTP_400_BAD_REQUEST)

        serializer = self.get_serializer(fpi)
        return Response({"created": created, "fpi": serializer.data},
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @extend_schema(
        description="Check FPI status for a work order at a step",
        parameters=[
            OpenApiParameter(name='work_order', description='Work order UUID', required=True, type=str),
            OpenApiParameter(name='step', description='Step UUID', required=True, type=str),
            OpenApiParameter(name='part', description="Part UUID — answers for its context "
                             "under the step's scope (its machine, for Per Equipment)",
                             required=False, type=str),
        ],
        responses={200: dict}
    )
    @action(detail=False, methods=['get'], url_path='check-status')
    def check_status(self, request):
        """Check if FPI requirement is satisfied for a work order/step."""
        from Tracker.models import FPIStatus, Steps

        work_order_id = request.query_params.get('work_order')
        step_id = request.query_params.get('step')

        if not work_order_id or not step_id:
            return Response(
                {"detail": "work_order and step query params required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Use tenant-scoped query
        tenant = self.tenant
        try:
            step = Steps.objects.filter(tenant=tenant).get(id=step_id)
        except Steps.DoesNotExist:
            return Response(
                {"detail": "Step not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        # Check if step requires FPI
        requires_fpi = getattr(step, 'requires_first_piece_inspection', False)
        if not requires_fpi:
            return Response({
                "requires_fpi": False,
                "satisfied": True,
                "message": "Step does not require FPI"
            })

        # The records for the context this part (or today's shift) needs under the
        # step's scope — services/qms/fpi_scope.py.
        from Tracker.models import Parts, WorkOrder
        from Tracker.services.qms.fpi_scope import context_for, records_for
        work_order = WorkOrder.objects.filter(tenant=tenant, id=work_order_id).first()
        if work_order is None:
            return Response({"detail": "Work order not found"}, status=status.HTTP_404_NOT_FOUND)
        part_id = request.query_params.get('part')
        part = Parts.objects.filter(tenant=tenant, id=part_id).first() if part_id else None
        # The context the part's start would be in — for a part not started yet, the
        # machine planned for it now (first_piece.start_context), as the start judges it.
        if part is not None:
            from Tracker.models import StepExecution
            from Tracker.services.qms.first_piece import start_context
            visit = StepExecution.get_current_execution(part)
            if visit is not None and str(visit.step_id) != str(step.id):
                visit = None
            ctx = start_context(step, work_order, part, visit)
        else:
            ctx = context_for(step, work_order, part=part)
        records = records_for(step, work_order, ctx)
        latest = records.first()
        passed_fpi = records.filter(status__in=[FPIStatus.PASSED, FPIStatus.WAIVED]).exists()
        # A part made before a declared new setup is covered by that setup's first piece
        # (user ruling 2026-11-11): it isn't "required" again.
        if not passed_fpi and part is not None:
            from Tracker.services.qms.fpi_scope import made_under_old_setup
            passed_fpi = made_under_old_setup(step, work_order, part)
        # The pass a buy-off authority may void if it was given in error.
        passed_id = (records.filter(status=FPIStatus.PASSED)
                     .values_list('id', flat=True).first())
        pending_fpi = records.filter(status=FPIStatus.PENDING).select_related('designated_part').first()
        can_sign_off = bool(request.user.has_tenant_perm('sign_off_fpi'))
        # A waiver is corrected by a new first piece (B2), by a buy-off authority.
        waived_id = str(latest.id) if latest is not None and latest.status == FPIStatus.WAIVED else None

        # First-piece state: is the designated first piece's inspection done
        # (so a buy-off is now possible)? Drives the operator banner's wording
        # ("complete the inspection below" vs "awaiting buy-off"). Read-only —
        # we never designate here (that happens at get-or-create / pass).
        designated = pending_fpi.designated_part if pending_fpi else None
        # The first piece's parts (the first N started in the context). Ready for a
        # buy-off when every one has finished the step's inspection — the same test
        # `pass_inspection` applies, so the buttons show exactly when Pass would succeed.
        from Tracker.services.qms.first_piece import first_piece_part_ids, pieces_missing, quantity
        pieces = []
        first_piece_ready = False
        if pending_fpi is not None:
            from Tracker.models import StepExecution
            pieces = list(Parts.objects.filter(  # tenant-safe: .objects auto-scopes
                id__in=first_piece_part_ids(pending_fpi)).order_by('ERP_id'))
            first_piece_ready = bool(pieces) and not pieces_missing(pending_fpi)
            for piece in pieces:
                se = StepExecution.get_current_execution(piece)
                if (se is None or str(se.step_id) != str(step_id)
                        or _buy_off_blockers(pending_fpi, se, piece)):
                    first_piece_ready = False
                    break

        return Response({
            "requires_fpi": True,
            "satisfied": passed_fpi,
            "passed_fpi_id": str(passed_id) if passed_id else None,
            "has_pending": pending_fpi is not None,
            "pending_fpi_id": str(pending_fpi.id) if pending_fpi else None,
            "designated_part_id": str(designated.id) if designated else None,
            "designated_part_label": designated.ERP_id if designated else None,
            # Every part of the pending first piece, and how many it takes.
            "first_piece_parts": [{"id": str(p.id), "label": p.ERP_id} for p in pieces],
            "quantity": quantity(step),
            "first_piece_ready": first_piece_ready,
            # Whether THIS user may buy off (drives showing the sign-off action
            # vs an "awaiting buy-off" message to the operator).
            "can_sign_off": can_sign_off,
            # Who the first piece is for under the step's scope ("" per work order):
            # "the 28 Oct shift", "CNC-1". `context_known` is False for a Per
            # Equipment step whose machine isn't recorded for this part.
            "scope": step.fpi_scope,
            "context_label": ctx.label,
            "context_known": ctx.known,
            "equipment_id": str(ctx.equipment_id) if ctx.equipment_id else None,
            # The standing waiver, when the newest record is one — a buy-off
            # authority may correct it by starting a new first piece.
            "waived_fpi_id": waived_id,
            "can_restart": bool(waived_id) and can_sign_off,
            # How the step's author asked a release to be signed. The buy-off is
            # this step's QA release, so it meets the same bar — and the dialog
            # needs to know up front, or an inspector signing from their own
            # session is refused with no field to comply in.
            "assurance": step.first_piece_assurance,
            "message": "FPI passed" if passed_fpi else "FPI required",
        })


# ===== STEP EXECUTION MEASUREMENT VIEWSETS =====

@extend_schema_view(
    list=extend_schema(
        description="List step execution measurements with filtering",
        parameters=[
            OpenApiParameter(name='step_execution', description='Filter by step execution UUID', required=False, type=str),
            OpenApiParameter(name='measurement_definition', description='Filter by measurement definition UUID', required=False, type=str),
            OpenApiParameter(name='is_within_spec', description='Filter by spec compliance', required=False, type=bool),
        ]
    ),
    create=extend_schema(description="Record a new measurement"),
    retrieve=extend_schema(description="Retrieve a specific measurement"),
)
class StepExecutionMeasurementViewSet(TenantScopedMixin, ListMetadataMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing measurements recorded during step execution.

    Measurements are validated against MeasurementDefinition specs
    and can block step advancement if out of spec.
    """
    from Tracker.models import StepExecutionMeasurement
    # counting-ok: the readings' own record endpoint lists every row; reports count.
    queryset = StepExecutionMeasurement.unscoped.all()
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['step_execution', 'batch_execution', 'measurement_definition',
                        'is_within_spec', 'equipment']
    ordering_fields = ['recorded_at', 'created_at']
    ordering = ['-recorded_at']

    def get_serializer_class(self):
        from Tracker.serializers.qms import StepExecutionMeasurementSerializer
        return StepExecutionMeasurementSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            from Tracker.models import StepExecutionMeasurement
            return StepExecutionMeasurement.objects.none()

        # Call super() to apply tenant scoping from TenantScopedMixin
        qs = super().get_queryset().select_related(
            'step_execution', 'step_execution__part', 'step_execution__step',
            'measurement_definition', 'recorded_by', 'equipment'
        )
        # The list is the readings that stand; one superseded by a re-capture after a
        # void stays retrievable by id (its history), not listed beside its successor.
        if self.action == 'list':
            qs = qs.filter(is_current_version=True)
        return qs

    def _refuse_failed_gauge(self, serializer):
        from rest_framework.exceptions import ValidationError
        from Tracker.services.mes.equipment import gauge_refusal
        if 'equipment' in serializer.validated_data:
            refusal = gauge_refusal(serializer.validated_data['equipment'])
            if refusal:
                raise ValidationError({'equipment': refusal})

    # A recorded reading is evidence: it is never edited or deleted. A wrong one is
    # voided and captured again (the report's void / re-capture), which keeps both.
    http_method_names = ['get', 'post', 'head', 'options']

    def perform_create(self, serializer):
        """Set recorded_by from request."""
        self._refuse_failed_gauge(serializer)
        serializer.save(recorded_by=self.request.user)

    @extend_schema(
        description="Record multiple measurements at once for a step execution",
        request={"application/json": {"type": "object", "properties": {
            "step_execution": {"type": "string", "format": "uuid"},
            "measurements": {"type": "array", "items": {
                "type": "object",
                "required": ["measurement_definition", "substep"],
                "properties": {
                    "measurement_definition": {"type": "string", "format": "uuid"},
                    # Required: `substep.is_inspection_point` is what decides
                    # whether a reading is process data only or also lands an
                    # inspection record. Without it there is no way to make that
                    # call, which is how this endpoint used to skip it entirely.
                    "substep": {"type": "string", "format": "uuid"},
                    "value": {"type": "number"},
                    "string_value": {"type": "string"},
                    "equipment": {"type": "string", "format": "uuid"},
                    "sample_number": {"type": "integer"}
                }
            }}
        }}},
        responses={201: dict}
    )
    @action(detail=False, methods=['post'], url_path='bulk-record')
    def bulk_record(self, request):
        """Record multiple measurements at once for a step execution."""
        from Tracker.models import StepExecution, MeasurementDefinition, Equipments, Substep
        from Tracker.services.qms.inline_capture import record_dwi_measurement

        step_execution_id = request.data.get('step_execution')
        measurements_data = request.data.get('measurements', [])

        if not step_execution_id:
            return Response(
                {"detail": "step_execution is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not measurements_data:
            return Response(
                {"detail": "measurements array is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Use tenant-scoped queries
        tenant = self.tenant
        try:
            step_execution = StepExecution.objects.filter(tenant=tenant).get(id=step_execution_id)
        except StepExecution.DoesNotExist:
            return Response(
                {"detail": "Step execution not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        created_measurements = []
        errors = []

        for i, meas_data in enumerate(measurements_data):
            defn_id = meas_data.get('measurement_definition')
            if not defn_id:
                errors.append({"index": i, "detail": "measurement_definition required"})
                continue

            substep_id = meas_data.get('substep')
            if not substep_id:
                errors.append({"index": i, "detail": "substep required"})
                continue

            try:
                defn = MeasurementDefinition.objects.filter(tenant=tenant).get(id=defn_id)
            except MeasurementDefinition.DoesNotExist:
                errors.append({"index": i, "detail": f"MeasurementDefinition {defn_id} not found"})
                continue

            try:
                substep = Substep.objects.filter(tenant=tenant).get(id=substep_id)
            except Substep.DoesNotExist:
                errors.append({"index": i, "detail": f"Substep {substep_id} not found"})
                continue

            equipment = None
            if meas_data.get('equipment'):
                try:
                    equipment = Equipments.objects.filter(tenant=tenant).get(id=meas_data['equipment'])
                except Equipments.DoesNotExist:
                    errors.append({"index": i, "detail": f"Equipment {meas_data['equipment']} not found"})
                    continue

            # Through the capture service, not StepExecutionMeasurement.objects
            # .create(). This used to write the row directly, which skipped the
            # Tier 1 / Tier 2 split: a reading on an inspection-point substep
            # got process data and no QualityReports row, no MeasurementResult
            # and none of the report side effects. The operator runtime has
            # always gone through this service; this endpoint was a second way
            # in that quietly did less.
            try:
                measurement = record_dwi_measurement(
                    step_execution=step_execution,
                    substep=substep,
                    measurement_definition=defn,
                    value=meas_data.get('value'),
                    value_string=meas_data.get('string_value', ''),
                    recorded_by=request.user,
                    equipment=equipment,
                    sample_number=meas_data.get('sample_number'),
                )
            except ValueError as exc:
                errors.append({"index": i, "detail": str(exc)})
                continue
            created_measurements.append(measurement)

        serializer = self.get_serializer(created_measurements, many=True)

        return Response({
            "created_count": len(created_measurements),
            "error_count": len(errors),
            "measurements": serializer.data,
            "errors": errors if errors else None
        }, status=status.HTTP_201_CREATED)

    @extend_schema(
        description="Get required measurements for a step execution",
        parameters=[
            OpenApiParameter(name='step_execution', description='Step execution UUID', required=True, type=str),
        ],
        responses={200: dict}
    )
    @action(detail=False, methods=['get'], url_path='required')
    def required_measurements(self, request):
        """
        Get required measurements for a step execution.

        Returns list of MeasurementDefinitions required for the step,
        with status indicating whether each has been recorded.
        """
        from Tracker.models import StepExecution, MeasurementDefinition

        step_execution_id = request.query_params.get('step_execution')
        if not step_execution_id:
            return Response(
                {"detail": "step_execution query param required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Use tenant-scoped queries
        tenant = self.tenant
        try:
            step_execution = StepExecution.objects.filter(tenant=tenant).select_related('step').get(id=step_execution_id)
        except StepExecution.DoesNotExist:
            return Response(
                {"detail": "Step execution not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        step = step_execution.step

        # Get measurement definitions for this step (tenant-scoped)
        definitions = MeasurementDefinition.objects.filter(tenant=tenant, step=step)

        # Get already recorded measurements using tenant-scoped queryset
        recorded = self.get_queryset().filter(
            step_execution=step_execution
        ).values_list('measurement_definition_id', flat=True)
        recorded_set = set(recorded)

        results = []
        missing_required = []

        for defn in definitions:
            is_recorded = defn.id in recorded_set
            results.append({
                'id': str(defn.id),
                'label': defn.label,
                'type': defn.type,
                'unit': defn.unit,
                'nominal': float(defn.nominal) if defn.nominal is not None else None,  # 0 is a value (round-3 #17)
                'upper_tol': float(defn.upper_tol) if defn.upper_tol is not None else None,
                'lower_tol': float(defn.lower_tol) if defn.lower_tol is not None else None,
                'required': defn.required,
                'is_recorded': is_recorded,
            })

            if defn.required and not is_recorded:
                missing_required.append(defn.label)

        return Response({
            "step_execution_id": str(step_execution_id),
            "step_name": step.name,
            "definitions": results,
            "total_required": sum(1 for d in definitions if d.required),
            "total_recorded": len(recorded_set),
            "missing_required": missing_required,
            "all_required_recorded": len(missing_required) == 0,
        })

    @extend_schema(
        description="Check measurement compliance for a step execution",
        parameters=[
            OpenApiParameter(name='step_execution', description='Step execution UUID', required=True, type=str),
        ],
        responses={200: dict}
    )
    @action(detail=False, methods=['get'], url_path='check-compliance')
    def check_compliance(self, request):
        """
        Check if all measurements for a step execution are within spec.

        Returns summary of measurement compliance status.
        """
        from Tracker.models import StepExecution

        step_execution_id = request.query_params.get('step_execution')
        if not step_execution_id:
            return Response(
                {"detail": "step_execution query param required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Use tenant-scoped query
        tenant = self.tenant
        try:
            step_execution = StepExecution.objects.filter(tenant=tenant).get(id=step_execution_id)
        except StepExecution.DoesNotExist:
            return Response(
                {"detail": "Step execution not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        # Use tenant-scoped queryset
        measurements = self.get_queryset().filter(
            step_execution=step_execution
        ).select_related('measurement_definition')

        total = measurements.count()
        within_spec = measurements.filter(is_within_spec=True).count()
        out_of_spec = measurements.filter(is_within_spec=False).count()
        not_applicable = measurements.filter(is_within_spec__isnull=True).count()

        out_of_spec_details = []
        for m in measurements.filter(is_within_spec=False):
            out_of_spec_details.append({
                'id': str(m.id),
                'label': m.measurement_definition.label,
                'value': float(m.value) if m.value is not None else m.string_value,  # a 0.0 reading is 0
                'nominal': (float(m.measurement_definition.nominal)
                            if m.measurement_definition.nominal is not None else None),
            })

        return Response({
            "step_execution_id": str(step_execution_id),
            "total_measurements": total,
            "within_spec": within_spec,
            "out_of_spec": out_of_spec,
            "not_applicable": not_applicable,
            "all_pass": out_of_spec == 0 and total > 0,
            "out_of_spec_details": out_of_spec_details,
        })
