# viewsets/training.py - Training Management ViewSets
from datetime import timedelta

from django.db.models import Q
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiParameter, inline_serializer
from rest_framework import viewsets, status, filters, serializers
from rest_framework.decorators import action
from rest_framework.views import APIView
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.response import Response

from Tracker.models import (
    EquipmentType, JobRole, Processes, TrainingRecord, TrainingRequirement, TrainingType, User,
)
from Tracker.serializers.csv_import import BaseCSVImportSerializer, create_import_serializer_for_model
from Tracker.services.csv_utils import parse_date
from Tracker.serializers.training import (
    TrainingTypeSerializer,
    TrainingRecordSerializer,
    TrainingRequirementSerializer,
    TrainingMatrixSerializer,
    TrainingDueItemSerializer,
    JobRoleSerializer,
)
from Tracker.services.training import build_training_matrix
from Tracker.services.core.clock import tenant_today
from .base import TenantScopedMixin, query_int
from .core import ListMetadataMixin
from .qms import _require_step_content_editable


def _require_process_routing_editable(process):
    """Refuse a change to a non-draft process's whole-process training requirements."""
    from rest_framework.exceptions import ValidationError
    if process is not None and not process.is_editable:
        raise ValidationError({"process": (
            "This process isn't a draft, so the training it requires changes only through "
            "a new version. Open a draft of the process to change it.")})
from .mixins import CSVImportMixin, DataExportMixin, VersionHistoryMixin


def _require_requirement_editable(instance=None, values=None):
    """The one lock check for writing a training requirement (API create/update/delete
    and the spreadsheet import): the step or process it names now, and the one it will
    name, must be editable — a step's own requirements are step content, a process's
    are its routing's (an approved version changes only through a new one). A PATCH
    moving a requirement ONTO an approved step was let through (only the old step was
    checked), and the import checked nothing."""
    values = values or {}
    if instance is not None:
        _require_step_content_editable(instance.step)
        _require_process_routing_editable(instance.process)
    _require_step_content_editable(values.get('step'))
    _require_process_routing_editable(values.get('process'))


# ===== TRAINING TYPE VIEWSET =====

@extend_schema_view(
    list=extend_schema(
        description="List all training types",
        parameters=[
            OpenApiParameter(name='search', description='Search by name or description', required=False, type=str),
        ]
    ),
    create=extend_schema(description="Create a new training type"),
    retrieve=extend_schema(description="Retrieve a specific training type"),
    update=extend_schema(description="Update a training type"),
    partial_update=extend_schema(description="Partially update a training type"),
    destroy=extend_schema(description="Soft delete a training type")
)
class TrainingTypeViewSet(VersionHistoryMixin, TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                          viewsets.ModelViewSet):
    """
    ViewSet for managing training types.

    Training types define categories of training/qualifications that personnel can hold,
    such as 'Blueprint Reading', 'CMM Operation', or 'Soldering IPC-A-610'.
    """
    queryset = TrainingType.unscoped.all()
    serializer_class = TrainingTypeSerializer
    # Versioned: an import's edit versions the way the API's does
    # (TrainingTypeSerializer.update). A name matches the current one.
    csv_import_serializer = create_import_serializer_for_model(
        TrainingType, lookup_fields=['id', 'name'])
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['validity_period_days']
    search_fields = ['name', 'description']
    ordering_fields = ['name', 'validity_period_days', 'created_at']
    ordering = ['name']
    pagination_class = LimitOffsetPagination

    def get_queryset(self):
        """Current versions only when listing.

        TrainingType is versioned, so an edit leaves the superseded row behind and
        the list showed both. Scoped to `list` (as `WorkCenterViewSet` does) rather
        than the class queryset because `TrainingRecord.training_type` stays on the
        version a record was earned against — a by-id fetch of that version must
        keep working.
        """
        if getattr(self, 'swagger_fake_view', False):
            return TrainingType.objects.none()
        qs = super().get_queryset()
        if self.action == 'list':
            qs = qs.filter(is_current_version=True)
        return qs

    def perform_destroy(self, instance):
        # Its requirements go with it (services.training.archive_training_type).
        from Tracker.services.training import archive_training_type
        archive_training_type(instance)


# ===== TRAINING RECORD VIEWSET =====

class _TrainingRecordImport(BaseCSVImportSerializer):
    """A training record is evidence that someone was trained: an import adds records
    (through the service, so the expiry defaults from the training type) and never
    rewrites one. A row matching an existing record that changes nothing — the same
    sheet loaded twice — is a no-op; one that would change it is refused."""

    def find_existing(self, data):
        # Match on the date the cell reads as, not the text typed (as calibration does).
        raw = data.get('completed_date')
        parsed = parse_date(raw) if raw not in (None, '') else None
        if parsed is not None:
            data = {**data, 'completed_date': parsed.date()}
        return super().find_existing(data)

    def create_instance(self, data):
        from Tracker.services.training import create_training_record
        if self.tenant:
            data['tenant'] = self.tenant
        _ignore_level_of_completion_only(data)
        # Who loads the sheet certifies the rows: their own record is self-certified, as
        # on the form.
        return create_training_record(certified_by=self.user, **data)

    def update_instance(self, instance, data):
        _ignore_level_of_completion_only(data)
        if any(getattr(instance, f, None) != v for f, v in data.items()):
            raise serializers.ValidationError(
                "Training records are evidence; an import adds them, it doesn't change "
                "them. Correct this one on its page.")
        self.unchanged = True  # matched, and as the row says
        return instance



def _ignore_level_of_completion_only(data):
    """A completion-only training is done or not done (required_level): a Level the
    sheet carries for one is ignored rather than written (ruling 12/29) — the record
    keeps the default — so stray levels stop accumulating; the row isn't refused for it."""
    training_type = data.get('training_type')
    if training_type is not None and getattr(training_type, 'completion_only', False):
        data.pop('level', None)


def _not_superseded(qs):
    """Drop records the person has since renewed: a later record of the same training
    type replaces it, so the old one's expiry is no reminder (walk 2026-10-20 — a
    renewed L1 kept showing under Expiring Soon).

    The same training means the same type LINEAGE: a renewal recorded against a newer
    version of the type replaces one against the old version (hunt #16 — matching the
    exact version left the old record expiring beside its renewal). Only a renewal at the
    same or higher level counts (services.training.renewed_record_ids — the one rule the
    reminders and the printed record read; ruling 12/28). A deleted training type's
    records are history, not reminders (LIVE_TYPE; ruling 12/29)."""
    from Tracker.services.training import LIVE_TYPE, renewed_record_ids
    qs = qs.filter(LIVE_TYPE)
    return qs.exclude(id__in=renewed_record_ids(list(qs.select_related("training_type"))))

@extend_schema_view(
    list=extend_schema(
        description="List training records with filtering",
        parameters=[
            OpenApiParameter(name='user', description='Filter by user ID', required=False, type=int),
            OpenApiParameter(name='training_type', description='Filter by training type ID', required=False, type=str),
            OpenApiParameter(name='trainer', description='Filter by trainer user ID', required=False, type=int),
            OpenApiParameter(name='status', description='Filter by status (current, expiring_soon, expired)', required=False, type=str),
        ]
    ),
    create=extend_schema(description="Create a new training record"),
    retrieve=extend_schema(description="Retrieve a specific training record"),
    update=extend_schema(description="Update a training record"),
    partial_update=extend_schema(description="Partially update a training record"),
    destroy=extend_schema(description="Soft delete a training record")
)
class TrainingRecordViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                            viewsets.ModelViewSet):
    """
    ViewSet for managing training records.

    Training records track when a user has completed a specific training,
    including completion date, expiration, and trainer information.
    """
    queryset = TrainingRecord.unscoped.all()
    serializer_class = TrainingRecordSerializer
    # One record is one person's one training on one day. People by email.
    csv_import_serializer = create_import_serializer_for_model(
        TrainingRecord,
        lookup_fields=['id', ('user', 'training_type', 'completed_date')],
        extra_fk_fields={
            'user': (User, ['email', 'username', 'id']),
            'trainer': (User, ['email', 'username', 'id']),
            'training_type': (TrainingType, ['name', 'id']),
        },
        base=_TrainingRecordImport)
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['user', 'training_type', 'trainer', 'level']
    search_fields = ['user__username', 'user__first_name', 'user__last_name', 'training_type__name', 'notes']
    ordering_fields = ['completed_date', 'expires_date', 'level', 'created_at']
    ordering = ['-completed_date']
    pagination_class = LimitOffsetPagination

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return TrainingRecord.objects.none()

        qs = super().get_queryset()
        qs = qs.select_related('user', 'training_type', 'trainer')

        # Filter by computed status if provided
        status_filter = self.request.query_params.get('status')
        if status_filter:
            today = tenant_today(self.tenant)
            thirty_days = today + timedelta(days=30)

            if status_filter == 'current':
                # Current: no expiration or expires_date >= today and not within 30 days
                qs = qs.filter(
                    Q(expires_date__isnull=True) |
                    Q(expires_date__gt=thirty_days)
                )
            elif status_filter == 'expiring_soon':
                # Expiring soon: expires within 30 days but not yet expired
                qs = _not_superseded(qs.filter(
                    expires_date__lte=thirty_days,
                    expires_date__gte=today
                ))
            elif status_filter == 'expired':
                # Expired: expires_date < today
                qs = _not_superseded(qs.filter(expires_date__lt=today))

        return qs

    @extend_schema(
        description="Get training records for the current authenticated user",
        responses={200: TrainingRecordSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='my-training')
    def my_training(self, request):
        """Return all training records for the current user.

        Routed through the viewset's pagination class so the response
        shape matches the schema-generated `PaginatedTrainingRecordList`.
        Without this the bare-list response trips Zodios's response
        validation on the frontend.
        """
        qs = self.get_queryset().filter(user=request.user)
        page = self.paginate_queryset(qs)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(qs, many=True).data)

    @extend_schema(
        description="Get training records expiring within N days (default 30)",
        parameters=[
            OpenApiParameter(name='days', description='Days until expiration', required=False, type=int, default=30),
        ],
        responses={200: TrainingRecordSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='expiring-soon')
    def expiring_soon(self, request):
        """Return training records expiring within N days."""
        days = query_int(request, 'days', 30)
        today = tenant_today(self.tenant)
        cutoff = today + timedelta(days=days)

        qs = _not_superseded(self.get_queryset().filter(
            expires_date__lte=cutoff,
            expires_date__gte=today
        )).order_by('expires_date')

        page = self.paginate_queryset(qs)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(qs, many=True).data)

    @extend_schema(
        description="Get all expired training records",
        responses={200: TrainingRecordSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='expired')
    def expired(self, request):
        """Return all expired training records."""
        today = tenant_today(self.tenant)
        qs = _not_superseded(self.get_queryset().filter(expires_date__lt=today)).order_by('-expires_date')
        page = self.paginate_queryset(qs)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(qs, many=True).data)

    @extend_schema(
        description="Get training statistics summary",
        responses={200: inline_serializer(
            name='TrainingStats',
            fields={
                'total_records': serializers.IntegerField(),
                'current': serializers.IntegerField(),
                'expiring_soon': serializers.IntegerField(),
                'expired': serializers.IntegerField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='stats')
    def stats(self, request):
        """Return training statistics summary."""
        today = tenant_today(self.tenant)
        thirty_days = today + timedelta(days=30)

        qs = self.get_queryset()
        total = qs.count()

        # Current: no expiration or expires_date > 30 days from now
        current = qs.filter(
            Q(expires_date__isnull=True) | Q(expires_date__gt=thirty_days)
        ).count()

        # Expiring soon: within 30 days but not expired
        expiring_soon = _not_superseded(qs.filter(
            expires_date__lte=thirty_days,
            expires_date__gte=today
        )).count()

        # Expired (and not since renewed)
        expired = _not_superseded(qs.filter(expires_date__lt=today)).count()

        return Response({
            'total_records': total,
            'current': current,
            'expiring_soon': expiring_soon,
            'expired': expired,
        })


# ===== TRAINING REQUIREMENT VIEWSET =====

class _TrainingRequirementImportBase(BaseCSVImportSerializer):
    """A spreadsheet row writes a requirement through the same validating service as
    the API (exactly one target, no duplicate) — the import writes the model
    directly, bypassing `TrainingRequirementSerializer.create/update`."""

    def create_instance(self, data):
        from Tracker.services.training import create_training_requirement
        # An approved process's or step's requirements are refused, as in the app
        # (ruling 12/28: edit it through a new version or change request).
        _require_requirement_editable(values=data)
        # Same stamping as BaseCSVImportSerializer.create_instance.
        if self.tenant:
            data['tenant'] = self.tenant
        if self.user and hasattr(TrainingRequirement, 'created_by'):
            data['created_by'] = self.user
        return create_training_requirement(**data)

    def _save_in_place(self, instance, changes):
        from Tracker.services.training import update_training_requirement
        _require_requirement_editable(instance, changes)
        if self.user and hasattr(instance, 'modified_by'):
            instance.modified_by = self.user
        return update_training_requirement(instance, **changes)


@extend_schema_view(
    list=extend_schema(
        description="List training requirements with filtering",
        parameters=[
            OpenApiParameter(name='training_type', description='Filter by training type ID', required=False, type=str),
            OpenApiParameter(name='step', description='Filter by step ID', required=False, type=str),
            OpenApiParameter(name='process', description='Filter by process ID', required=False, type=str),
            OpenApiParameter(name='equipment_type', description='Filter by equipment type ID', required=False, type=str),
        ]
    ),
    create=extend_schema(description="Create a new training requirement"),
    retrieve=extend_schema(description="Retrieve a specific training requirement"),
    update=extend_schema(description="Update a training requirement"),
    partial_update=extend_schema(description="Partially update a training requirement"),
    destroy=extend_schema(description="Soft delete a training requirement")
)
class TrainingRequirementViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                                 viewsets.ModelViewSet):
    """
    ViewSet for managing training requirements.

    Training requirements link a TrainingType to work activities
    (Step, Process, or EquipmentType).
    """
    queryset = TrainingRequirement.unscoped.all()
    serializer_class = TrainingRequirementSerializer
    # A requirement is one training type on one target, so it is found by that pair
    # (the model's four unique constraints). Steps are `Process > Step`; a process by
    # name is its current version.
    csv_import_serializer = create_import_serializer_for_model(
        TrainingRequirement,
        lookup_fields=['id', ('training_type', 'step'), ('training_type', 'process'),
                       ('training_type', 'equipment_type'), ('training_type', 'job_role')],
        extra_fk_fields={
            'training_type': (TrainingType, ['name', 'id']),
            'process': (Processes, ['name', 'id']),
            'equipment_type': (EquipmentType, ['name', 'id']),
            'job_role': (JobRole, ['name', 'id']),
        },
        base=_TrainingRequirementImportBase)
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['training_type', 'step', 'process', 'equipment_type', 'job_role', 'all_staff',
                        'min_level']
    search_fields = ['training_type__name', 'step__name', 'process__name', 'equipment_type__name', 'job_role__name', 'notes']
    ordering_fields = ['training_type__name', 'min_level', 'created_at']
    ordering = ['training_type__name']
    pagination_class = LimitOffsetPagination

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return TrainingRequirement.objects.none()

        qs = super().get_queryset()
        return qs.select_related('training_type', 'step', 'process', 'equipment_type', 'job_role')

    # A step's own requirements are step content: an approved version's step keeps its own.
    # A process's whole-routing requirements are the routing's: only a draft's change
    # (ruling 2026-12-04); the rest change through a new version.
    def perform_create(self, serializer):
        _require_requirement_editable(values=serializer.validated_data)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        _require_requirement_editable(serializer.instance, serializer.validated_data)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        _require_requirement_editable(instance)
        super().perform_destroy(instance)

    @extend_schema(
        description="Get all training requirements for a specific step",
        parameters=[
            OpenApiParameter(name='step_id', description='Step ID', required=True, type=str),
        ],
        responses={200: TrainingRequirementSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='for-step')
    def for_step(self, request):
        """Return all training requirements for a specific step."""
        step_id = request.query_params.get('step_id')
        if not step_id:
            return Response({'detail': 'step_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        qs = self.get_queryset().filter(step_id=step_id)
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)

    @extend_schema(
        description="Get all training requirements for a specific process",
        parameters=[
            OpenApiParameter(name='process_id', description='Process ID', required=True, type=str),
        ],
        responses={200: TrainingRequirementSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='for-process')
    def for_process(self, request):
        """Return all training requirements for a specific process."""
        process_id = request.query_params.get('process_id')
        if not process_id:
            return Response({'detail': 'process_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        qs = self.get_queryset().filter(process_id=process_id)
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)


# ===== JOB ROLE VIEWSET =====

@extend_schema_view(
    list=extend_schema(
        description="List job roles",
        parameters=[
            OpenApiParameter(name='search', description='Search by name or description', required=False, type=str),
            OpenApiParameter(name='active', description='Filter by active flag', required=False, type=bool),
        ],
    ),
    create=extend_schema(description="Create a new job role"),
    retrieve=extend_schema(description="Retrieve a specific job role"),
    update=extend_schema(description="Update a job role"),
    partial_update=extend_schema(description="Partially update a job role"),
    destroy=extend_schema(description="Soft delete a job role"),
)
class JobRoleViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                     viewsets.ModelViewSet):
    """
    ViewSet for managing job roles (HR/organizational positions).

    Job roles carry required-competency profiles via TrainingRequirement rows
    scoped to the role, and users are assigned a primary role via User.job_role.
    """
    queryset = JobRole.unscoped.all()
    serializer_class = JobRoleSerializer
    csv_import_serializer = create_import_serializer_for_model(
        JobRole, lookup_fields=['id', 'name'])
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['active']
    search_fields = ['name', 'description']
    ordering_fields = ['name', 'created_at']
    ordering = ['name']
    pagination_class = LimitOffsetPagination

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return JobRole.objects.none()
        return super().get_queryset()


# ===== COMPETENCE MATRIX =====

class CompetenceMatrixView(APIView):
    """
    Read-only competency matrix aggregate: operators (rows) x training types
    (columns), each cell carrying the operator's current level, plus per-skill
    coverage (how many are qualified / expiring).

    A single JSON object (not a collection), so it's an APIView rather than a
    router ViewSet — a `list` action would make spectacular type the response as
    an array and break the generated client at runtime.

    Supervisor/HR surface — gated on the dedicated `view_training_matrix`
    permission (distinct from view_trainingrecord) so line operators don't see
    the org-wide grid.
    """

    @extend_schema(
        description="Operators x training-types competency matrix with per-skill "
                    "coverage counts. HR / quality view - requires view_training_matrix.",
        responses={200: TrainingMatrixSerializer},
    )
    def get(self, request):
        if not request.user.has_tenant_perm('view_training_matrix', request.tenant):
            return Response(
                {'detail': 'You do not have permission to view the training matrix.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        # `.objects` is tenant-scoped for the duration of the request, so the
        # aggregate is automatically limited to the caller's tenant.
        data = build_training_matrix()
        return Response(TrainingMatrixSerializer(data).data)


class TrainingDueView(APIView):
    """Required training that is missing, overdue or expiring — the Training → Due view.
    The same calculation as the "Training due" reminder schedule
    (`services.training.training_due`). Everyone's for change_trainingrecord holders;
    anyone else gets their own."""

    @extend_schema(
        parameters=[
            OpenApiParameter("expiring_within_days", int,
                             description="Also list training expiring within N days (default 30)."),
            OpenApiParameter("training_type", str, many=True,
                             description="Only these training types."),
        ],
        responses={200: TrainingDueItemSerializer(many=True)},
    )
    def get(self, request):
        from uuid import UUID
        from Tracker.services.training import training_due
        try:
            within = int(request.query_params.get('expiring_within_days', 30))
        except ValueError:
            return Response({'detail': 'expiring_within_days must be a whole number.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            type_ids = [UUID(t) for t in request.query_params.getlist('training_type')]
        except ValueError:
            return Response({'detail': 'training_type must be a training type id.'},
                            status=status.HTTP_400_BAD_REQUEST)
        # Colleagues' gaps are HR-sensitive: the whole register is for whoever records
        # training (QA, leads, managers); everyone else gets their own (walk 2026-11-30).
        everyone = request.user.has_tenant_perm('change_trainingrecord', request.tenant)
        items = training_due(request.tenant, expiring_within_days=max(within, 0),
                             training_type_ids=type_ids or None,
                             user=None if everyone else request.user)
        return Response(TrainingDueItemSerializer(items, many=True).data)
