# viewsets/calibration.py - Calibration Management ViewSets
from datetime import timedelta

from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiParameter, inline_serializer
from rest_framework import viewsets, filters, serializers
from rest_framework.decorators import action
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.response import Response

from Tracker.models import CalibrationRecord, Equipments
from Tracker.serializers.calibration import (
    CalibrationExposureSerializer,
    CalibrationRecordSerializer,
    CalibrationStatsSerializer,
)
from Tracker.services.core.clock import tenant_today
from .base import TenantScopedMixin
from .core import ListMetadataMixin
from Tracker.serializers.csv_import import (
    BaseCSVImportSerializer, create_import_serializer_for_model,
)
from Tracker.services.csv_utils import parse_date
from .mixins import CSVImportMixin, DataExportMixin


class _CalibrationRecordImport(BaseCSVImportSerializer):
    """A calibration record is evidence of what happened: an import adds records and
    never rewrites one. A row that matches an existing record and changes nothing (an
    unchanged export, imported back) is a no-op; one that would change it is refused."""

    def find_existing(self, data):
        # The combination compares a plain column as typed text, so `1/15/2026` never
        # matched the stored 2026-01-15. Match on the date it reads as.
        raw = data.get('calibration_date')
        parsed = parse_date(raw) if raw not in (None, '') else None
        if parsed is not None:
            data = {**data, 'calibration_date': parsed.date()}
        return super().find_existing(data)

    def update_instance(self, instance, data):
        if any(getattr(instance, f, None) != v for f, v in data.items()):
            raise serializers.ValidationError(
                "CalibrationRecord rows are records; an import adds them, it doesn't change them.")
        self.unchanged = True  # matched, and as the row says
        return instance


@extend_schema_view(
    list=extend_schema(
        description="List calibration records with filtering",
        parameters=[
            OpenApiParameter(name='equipment', description='Filter by equipment ID', required=False, type=str),
            OpenApiParameter(name='status', description='Filter by status (current, due_soon, overdue, failed)', required=False, type=str),
        ]
    ),
    create=extend_schema(description="Create a new calibration record"),
    retrieve=extend_schema(description="Retrieve a specific calibration record"),
    update=extend_schema(description="Update a calibration record"),
    partial_update=extend_schema(description="Partially update a calibration record"),
    destroy=extend_schema(description="Soft delete a calibration record")
)
class CalibrationRecordViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                               viewsets.ModelViewSet):
    """
    ViewSet for managing calibration records.

    Calibration records track calibration events for equipment, including:
    - Calibration date and due date
    - Result (pass, fail, limited)
    - Calibration type (scheduled, initial, after repair, etc.)
    - Traceability information (certificate number, standards used)
    - As-found/as-left status
    """
    queryset = CalibrationRecord.unscoped.all()
    serializer_class = CalibrationRecordSerializer
    # The exposure list names parts and their inspection results, so reading it takes
    # quality-report access on top of the calibration record's own view permission.
    action_permissions = {
        'exposure': ['view_qualityreports'],
        'exposure_export': ['view_qualityreports'],
    }
    # Create-only (see _CalibrationRecordImport). The same equipment + date + certificate
    # is the same calibration: it matches the existing record, so it is refused in
    # `create` mode and can't be changed in any mode — never a second record.
    # `certificate_number?`: a row with no certificate still matches — it means "the
    # uncertified calibration of this machine on this date". Without the `?` a blank
    # certificate skipped the check, so re-importing uncertified records duplicated them.
    csv_import_serializer = create_import_serializer_for_model(
        CalibrationRecord,
        lookup_fields=['id', ('equipment', 'calibration_date', 'certificate_number?')],
        extra_fk_fields={'equipment': (Equipments, ['serial_number', 'name', 'id'])},
        base=_CalibrationRecordImport)
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['equipment', 'result', 'calibration_type']
    search_fields = [
        'equipment__name', 'certificate_number', 'performed_by',
        'external_lab', 'standards_used', 'notes'
    ]
    ordering_fields = ['calibration_date', 'due_date', 'created_at']
    ordering = ['-calibration_date']
    pagination_class = LimitOffsetPagination

    @staticmethod
    def _latest(qs):
        """The latest calibration per equipment within `qs`. The viewset's base is
        `unscoped`, whose queryset lacks latest_per_equipment; a hasattr fallback here
        silently used EVERY record, so an old pass made an overdue gauge read current and
        the dashboard's buckets summed past the equipment count (QA Manager sweep
        2026-10-22).

        Of the gauges calibration planning covers (EquipmentQuerySet.calibration_planned,
        the reports' rule): an exempt, deleted, superseded or retired gauge's last record
        counted overdue on the dashboard (reports hunt 2a round 2, S1)."""
        from Tracker.models import Equipments
        planned = Equipments.objects.calibration_planned_chain_ids()  # tenant-safe: .objects auto-scopes
        # tenant-safe: ids from the tenant-scoped viewset queryset
        return (CalibrationRecord.objects.filter(id__in=qs.values('id'), equipment_id__in=planned)
                .latest_per_equipment())

    def get_serializer_context(self):
        """Each gauge's latest record, so an older one reads SUPERSEDED, not Current
        (walk 2026-12-02). Computed once per request over the tenant's records — the same
        rule as the dashboard and the status filter (`_latest`)."""
        context = super().get_serializer_context()
        if not getattr(self, 'swagger_fake_view', False) and getattr(self, 'tenant', None) is not None:
            context['latest_calibration_ids'] = set(  # tenant-safe: explicit tenant filter
                CalibrationRecord.objects.filter(tenant=self.tenant)
                .latest_per_equipment().values_list('id', flat=True))
        return context

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return CalibrationRecord.objects.none()

        qs = super().get_queryset()
        qs = qs.select_related('equipment', 'equipment__equipment_type')

        # Filter by computed status if provided
        status_filter = self.request.query_params.get('status')
        if status_filter:
            today = tenant_today(self.tenant)
            thirty_days = today + timedelta(days=30)
            # A gauge's status is its latest calibration's: the dashboard card counts
            # that way, and over every record an old superseded one matched too, so the
            # card's "+N more" opened a different count (round-1 #15).
            qs = self._latest(qs).select_related('equipment', 'equipment__equipment_type')

            if status_filter == 'current':
                # Current: not overdue and not failed
                qs = qs.filter(due_date__gte=today).exclude(result='FAIL')
            elif status_filter == 'due_soon':
                # Due soon: within 30 days but not overdue
                qs = qs.filter(
                    due_date__lte=thirty_days,
                    due_date__gte=today
                ).exclude(result='FAIL')
            elif status_filter == 'overdue':
                # Overdue: past due date (a failed one is counted as failed, as the card does)
                qs = qs.filter(due_date__lt=today).exclude(result='FAIL')
            elif status_filter == 'failed':
                # Failed result
                qs = qs.filter(result='FAIL')

        return qs

    @extend_schema(
        description="Get calibration records due within N days (default 30)",
        parameters=[
            OpenApiParameter(name='days', description='Days until due', required=False, type=int, default=30),
        ],
        responses={200: CalibrationRecordSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='due-soon')
    def due_soon(self, request):
        """Return calibration records due within N days (latest per equipment)."""
        days = int(request.query_params.get('days', 30))
        today = tenant_today(self.tenant)
        cutoff = today + timedelta(days=days)

        qs = self._latest(self.get_queryset())
        qs = qs.filter(due_date__lte=cutoff, due_date__gte=today).exclude(result='FAIL')
        qs = qs.order_by('due_date')

        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)

    @extend_schema(
        description="Get all overdue calibration records",
        responses={200: CalibrationRecordSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='overdue')
    def overdue(self, request):
        """Return all overdue calibration records (latest per equipment)."""
        today = tenant_today(self.tenant)

        qs = self._latest(self.get_queryset())
        # A gauge whose latest calibration FAILED is counted as failed, not overdue —
        # as the stats card counts it; listed here too, the list and card disagreed (N8).
        qs = qs.filter(due_date__lt=today).exclude(result='FAIL')
        qs = qs.order_by('due_date')

        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)

    @extend_schema(
        description="Get calibration statistics summary",
        responses={200: CalibrationStatsSerializer}
    )
    @action(detail=False, methods=['get'], url_path='stats')
    def stats(self, request):
        """Return calibration statistics summary."""
        today = tenant_today(self.tenant)
        thirty_days = today + timedelta(days=30)

        # Get base queryset with tenant scoping
        qs = self.get_queryset()

        latest_per_equipment = self._latest(qs)

        # Gauges with calibration records: one per gauge, whichever versions its records
        # sit on (an edited gauge counted twice — round-3 #19).
        total_equipment = latest_per_equipment.count()

        # Current calibrations (not overdue, not failed)
        current = latest_per_equipment.filter(
            due_date__gte=today
        ).exclude(result='FAIL').count()

        # Due soon (within 30 days)
        due_soon = latest_per_equipment.filter(
            due_date__lte=thirty_days,
            due_date__gte=today
        ).exclude(result='FAIL').count()

        # Overdue (a failed one is counted as failed, not again here)
        overdue = latest_per_equipment.filter(due_date__lt=today).exclude(result='FAIL').count()

        # Failed: the latest calibration failed — out of service until re-calibrated.
        # It sat in no bucket, so the dashboard's counts didn't add up.
        failed = latest_per_equipment.filter(result='FAIL').count()

        # Compliance rate
        compliance_rate = 0.0
        if total_equipment > 0:
            compliance_rate = round((current / total_equipment) * 100, 1)

        return Response({
            'total_equipment': total_equipment,
            'current_calibrations': current,
            'due_soon': due_soon,
            'overdue': overdue,
            'failed': failed,
            'compliance_rate': compliance_rate,
        })

    @extend_schema(
        description="Gauges the current user recently used whose calibration is "
                    "due soon or overdue - the personal pre-empt for the "
                    "point-of-use calibration gate.",
        parameters=[
            OpenApiParameter(name='used_within', description='Lookback window for usage (days)',
                             required=False, type=int, default=7),
            OpenApiParameter(name='due_within', description='Due horizon (days)',
                             required=False, type=int, default=7),
        ],
        # A raw dict schema has no `required`, so every field came out
        # optional and consumers had to guard fields the service always
        # sends. An inline_serializer marks them required.
        responses={200: inline_serializer(
            name='GaugeNagRow',
            fields={
                'equipment_id': serializers.CharField(),
                'equipment_name': serializers.CharField(),
                'due_date': serializers.DateField(),
                'days_until_due': serializers.IntegerField(),
                'overdue': serializers.BooleanField(),
                # The gauge's latest calibration failed: readings taken with it are suspect.
                'failed': serializers.BooleanField(),
            },
            many=True,
        )},
    )
    # pagination_class=None: the viewset paginates, so a `many=True` response
    # would otherwise be documented as a paginated envelope while this action
    # returns a bare list.
    @action(detail=False, methods=['get'], url_path='my-gauge-nag',
            pagination_class=None)
    def my_gauge_nag(self, request):
        """Equipment I used recently with calibration due soon / overdue."""
        from Tracker.services.qms.gauge_nag import my_gauge_nag
        used_within = int(request.query_params.get('used_within', 7))
        due_within = int(request.query_params.get('due_within', 7))
        return Response(my_gauge_nag(request.user, used_within, due_within))

    def _exposure(self):
        from Tracker.services.qms.calibration_exposure import exposure_for
        return exposure_for(self.get_object())

    @extend_schema(
        responses={200: CalibrationExposureSerializer,
                   400: inline_serializer(name="CalibrationExposureError",
                                          fields={"detail": serializers.CharField()})},
        description=("What the gauge measured between its last good calibration and this one, "
                     "which found it unfit (ISO 9001 7.1.5.2). A list to decide on; nothing "
                     "is quarantined or raised."))
    @action(detail=True, methods=['get'], url_path='exposure', pagination_class=None,
            filter_backends=[])
    def exposure(self, request, pk=None):
        from dataclasses import asdict
        from Tracker.services.qms.calibration_exposure import NotFoundUnfit, window_sentence
        try:
            exp = self._exposure()
        except NotFoundUnfit as e:
            return Response({'detail': str(e)}, status=400)
        data = {**asdict(exp), 'window_sentence': window_sentence(exp), 'count': len(exp.reports)}
        return Response(CalibrationExposureSerializer(data).data)

    @extend_schema(
        responses={(200, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'):
                   OpenApiTypes.BINARY},
        description="The exposure list as an .xlsx, with the window it was drawn from.")
    @action(detail=True, methods=['get'], url_path='exposure-export', pagination_class=None,
            filter_backends=[])
    def exposure_export(self, request, pk=None):
        from django.http import HttpResponse
        from Tracker.services.qms.calibration_exposure import NotFoundUnfit, exposure_workbook
        try:
            exp = self._exposure()
        except NotFoundUnfit as e:
            return Response({'detail': str(e)}, status=400)
        resp = HttpResponse(
            exposure_workbook(exp, request.tenant),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in exp.equipment_name)
        resp['Content-Disposition'] = (
            f'attachment; filename="measured_by_{name}_{exp.window_end:%Y-%m-%d}.xlsx"')
        return resp

    @extend_schema(
        description="Get calibration history for a specific piece of equipment",
        parameters=[
            OpenApiParameter(name='equipment_id', description='Equipment ID', required=True, type=str),
        ],
        responses={200: CalibrationRecordSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='for-equipment')
    def for_equipment(self, request):
        """Return all calibration records for a specific piece of equipment."""
        equipment_id = request.query_params.get('equipment_id')
        if not equipment_id:
            return Response({'detail': 'equipment_id is required'}, status=400)

        qs = self.get_queryset().filter(equipment_id=equipment_id).order_by('-calibration_date')
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)
