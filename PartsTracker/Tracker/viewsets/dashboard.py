"""
Dashboard ViewSet for Quality Analytics

Provides comprehensive API endpoints for the Analysis/Dashboard page:
- KPIs (CAPAs, NCRs, FPY)
- First Pass Yield trend over time
- Defect Pareto analysis
- In-process actions list
- Recent failed inspections
- Open dispositions
"""
from datetime import datetime, time, timedelta
from collections import defaultdict

from django.db.models import Count, Q, F
from django.db.models.functions import TruncDate
from django.utils import timezone
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiParameter
from drf_spectacular.types import OpenApiTypes
from rest_framework import viewsets, status, serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from Tracker.permissions import TenantAccessPermission
from Tracker.models import (
    CAPA,
    NCR,
    QualityReports,
    QuarantineDisposition,
    MaterialLot,
    Parts,
    QualityErrorsList,
    Steps,
    PartTypes,
)
from Tracker.services.core.clock import plant_tz, tenant_today
from .base import TenantAwareMixin


def _short(text, n=50):
    """A reason trimmed for a table cell; 'N/A' when there is none."""
    text = text or ''
    return text[:n] + '...' if len(text) > n else (text or 'N/A')


def _day_start(day, tz):
    """Midnight starting `day` on the plant's clock, as an aware datetime.

    The date-range endpoints bound `created_at` with these rather than with
    `created_at__date`, which buckets on the server's (UTC) day: a report made at
    7:30 pm in a UTC-5 plant is "tomorrow" in UTC and fell outside a range that
    ends today on the plant's clock.
    """
    return datetime.combine(day, time.min, tzinfo=tz)



def _quarantined_parts(parts):
    """Parts held in quarantine: what "Quarantined parts" counts and lists everywhere."""
    return parts.filter(archived=False, part_status='QUARANTINED')

class DashboardViewSet(TenantAwareMixin, viewsets.GenericViewSet):
    """
    ViewSet for Quality Dashboard / Analysis page.

    Endpoints:
        GET /api/dashboard/kpis/ - Key performance indicators
        GET /api/dashboard/fpy-trend/ - First pass yield over time
        GET /api/dashboard/defect-pareto/ - Defects by error type
        GET /api/dashboard/capa-status/ - CAPA status distribution
        GET /api/dashboard/in-process-actions/ - Active CAPAs list
        GET /api/dashboard/failed-inspections/ - Recent failed QA reports
        GET /api/dashboard/open-dispositions/ - Pending dispositions
    """
    permission_classes = [IsAuthenticated, TenantAccessPermission]

    @extend_schema(
        responses={200: inline_serializer(
            name='DashboardKPIsResponse',
            fields={
                'active_capas': serializers.IntegerField(),
                'open_ncrs': serializers.IntegerField(),
                'overdue_capas': serializers.IntegerField(),
                'parts_in_quarantine': serializers.IntegerField(),
                'current_fpy': serializers.FloatField(allow_null=True),
                'needed_repair_rate': serializers.FloatField(
                    allow_null=True,
                    help_text="Share of the window's inspections that found planned repair "
                              "work (REPAIR). Left out of current_fpy, which it sits beside."),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='kpis')
    def kpis(self, request):
        """
        Get key performance indicators for dashboard cards.

        Response:
        {
            "active_capas": 8,
            "open_ncrs": 12,
            "overdue_capas": 2,
            "parts_in_quarantine": 5,
            "current_fpy": 93.5
        }
        """
        tz = plant_tz(self.tenant)
        today = tenant_today(self.tenant)
        seven_days_ago = today - timedelta(days=7)

        # Active CAPAs (not closed)
        active_capas = self.qs_for_user(CAPA).filter(
            archived=False
        ).exclude(
            status='CLOSED'
        ).count()

        # Open NCRs — the same count NCR aging buckets and the needs-attention NCR item
        # use: NCRs, however many parts each covers.
        open_ncrs = self.qs_for_user(NCR).filter(archived=False, state='OPEN').count()

        # Overdue CAPAs
        overdue_capas = self.qs_for_user(CAPA).filter(
            archived=False,
            due_date__lt=today,
        ).exclude(
            status='CLOSED'
        ).count()

        # Parts in quarantine: status Quarantined — the one definition the home tile, the
        # needs-attention item and the Quarantined Parts page all use.
        parts_in_quarantine = _quarantined_parts(self.qs_for_user(Parts)).count()

        # Current FPY (7-day average)
        # A planned repair (REPAIR) is scoped work, not a first-pass failure: it is left
        # out of FPY on both sides and reported as its own rate.
        inspected = self.qs_for_user(QualityReports).live().filter(
            created_at__gte=_day_start(seven_days_ago, tz),
            archived=False,
            customer_return_receipt__isnull=True,  # a customer return's receipt FAIL is a field failure, not the step's (2026-11-30)
        )
        repairs_recent = inspected.filter(status='REPAIR').count()
        # PENDING has no result yet: out of FPY, not a not-pass.
        recent_reports = inspected.exclude(status__in=('REPAIR', 'PENDING'))
        total_recent = recent_reports.count()
        passed_recent = recent_reports.filter(status='PASS').count()
        current_fpy = round((passed_recent / total_recent * 100), 1) if total_recent > 0 else 0
        all_recent = total_recent + repairs_recent
        needed_repair_rate = round(repairs_recent / all_recent * 100, 1) if repairs_recent else None

        return Response({
            'active_capas': active_capas,
            'open_ncrs': open_ncrs,
            'overdue_capas': overdue_capas,
            'parts_in_quarantine': parts_in_quarantine,
            'current_fpy': current_fpy,
            'needed_repair_rate': needed_repair_rate,
        })

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
        ],
        responses={200: inline_serializer(
            name='FPYTrendResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
                'average': serializers.FloatField(),
                'total_inspections': serializers.IntegerField(),
                'total_passed': serializers.IntegerField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='fpy-trend')
    def fpy_trend(self, request):
        """
        Get First Pass Yield trend over time.

        Query params:
            days (optional): Number of days to include (default: 30)

        Response:
        {
            "data": [
                {"date": "2025-01-01", "label": "Jan 1", "fpy": 94.5, "total": 50, "passed": 47},
                ...
            ],
            "average": 93.2
        }
        """
        days = int(request.query_params.get('days', 30))
        tz = plant_tz(self.tenant)
        end_date = tenant_today(self.tenant)
        start_date = end_date - timedelta(days=days - 1)

        # Get daily counts
        daily_stats = self.qs_for_user(QualityReports).live().filter(
            created_at__gte=_day_start(start_date, tz),
            created_at__lt=_day_start(end_date + timedelta(days=1), tz),
            archived=False,
            customer_return_receipt__isnull=True,  # a customer return's receipt FAIL is a field failure, not the step's (2026-11-30)
        # Planned repairs aren't first-pass failures, and PENDING has no result yet.
        ).exclude(status__in=('REPAIR', 'PENDING')).annotate(
            date=TruncDate('created_at', tzinfo=tz)
        ).values('date').annotate(
            total=Count('id'),
            passed=Count('id', filter=Q(status='PASS'))
        ).order_by('date')

        # Convert to dict for easy lookup
        stats_by_date = {s['date']: s for s in daily_stats}

        # Build complete series (including days with no data)
        data = []
        total_passed = 0
        total_inspections = 0
        day_tz = tz

        current_date = start_date
        while current_date <= end_date:
            stats = stats_by_date.get(current_date, {'total': 0, 'passed': 0})
            total = stats['total']
            passed = stats['passed']
            fpy = round((passed / total * 100), 1) if total > 0 else None

            total_passed += passed
            total_inspections += total

            data.append({
                'date': current_date.isoformat(),
                'label': current_date.strftime('%b %d'),
                'fpy': fpy,
                'total': total,
                'passed': passed,
                # The plant's midnight: naive, .timestamp() read it in the machine's zone.
                'ts': int(timezone.datetime.combine(current_date, timezone.datetime.min.time(),
                                                    tzinfo=day_tz).timestamp() * 1000),
            })
            current_date += timedelta(days=1)

        average_fpy = round((total_passed / total_inspections * 100), 1) if total_inspections > 0 else 0

        return Response({
            'data': data,
            'average': average_fpy,
            'total_inspections': total_inspections,
            'total_passed': total_passed,
        })

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
            OpenApiParameter(name='limit', type=int, required=False, default=10, description='Max number of error types'),
            # Cross-facet: this breakdown IS the defect_type axis and doubles as
            # the control that sets it, so it deliberately does not filter by
            # defect_type -- doing so would leave a single bar at 100% and no
            # way to pick anything else. It does respect the other two, so
            # narrowing to a part type narrows which defects are counted.
            OpenApiParameter(name='process', type=str, required=False, description='Filter by step/process name'),
            OpenApiParameter(name='part_type', type=str, required=False, description='Filter by part type name'),
        ],
        responses={200: inline_serializer(
            name='DefectParetoResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
                'total': serializers.IntegerField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='defect-pareto')
    def defect_pareto(self, request):
        """
        Get defect counts by error type for Pareto analysis.

        Query params:
            days (optional): Number of days to include (default: 30)
            limit (optional): Max number of error types (default: 10)

        Response:
        {
            "data": [
                {"error_type": "Dimensional", "count": 18, "cumulative": 33},
                {"error_type": "Scratch", "count": 14, "cumulative": 59},
                ...
            ],
            "total": 54
        }
        """
        days = int(request.query_params.get('days', 30))
        limit = int(request.query_params.get('limit', 10))
        process = request.query_params.get('process')
        part_type = request.query_params.get('part_type')
        start_date = timezone.now() - timedelta(days=days)

        # Get counts by error type through QualityReportDefect -> QualityReports
        # Path: QualityErrorsList -> report_instances (QualityReportDefect) -> report (QualityReports)
        # Every condition on `report_instances` goes in ONE filter() call. Chained
        # filter() calls across a multi-valued relation each add their own JOIN,
        # so Count('report_instances') would count the cross-product: filtering
        # to one process tripled the counts, reporting more defects for a single
        # station than the whole shop had.
        error_filters = {
            'report_instances__report__created_at__gte': start_date,
            'report_instances__report__status': 'FAIL',
            # A rework's corrections aren't counted again (user ruling 2026-12-09, F3).
            'report_instances__is_correction': False,
            'archived': False,
        }
        # Same matching as defect-records / defect-trend, reached through the
        # report the error instance hangs off.
        if process:
            error_filters['report_instances__report__step__name__icontains'] = process
        if part_type:
            error_filters['report_instances__report__part__part_type__name__icontains'] = part_type

        error_counts = self.qs_for_user(QualityErrorsList).filter(**error_filters).values(
            'error_name'
        ).annotate(
            count=Count('report_instances')
        ).order_by('-count')[:limit]

        # Calculate cumulative percentages
        data = list(error_counts)
        total = sum(d['count'] for d in data)

        cumulative = 0
        for d in data:
            cumulative += d['count']
            d['cumulative'] = round((cumulative / total * 100)) if total > 0 else 0
            # Rename for frontend consistency
            d['errorType'] = d.pop('error_name') or 'Unknown'

        return Response({
            'data': data,
            'total': total,
        })

    @extend_schema(
        responses={200: inline_serializer(
            name='CAPAStatusResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
                'total': serializers.IntegerField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='capa-status')
    def capa_status(self, request):
        """
        Get CAPA status distribution for pie chart.

        Response:
        {
            "data": [
                {"status": "Open", "value": 2},
                {"status": "In Progress", "value": 4},
                {"status": "Pending Verification", "value": 2}
            ],
            "total": 8
        }
        """
        status_counts = self.qs_for_user(CAPA).filter(
            archived=False
        ).exclude(
            status='CLOSED'
        ).values('status').annotate(
            value=Count('id')
        ).order_by('status')

        # Map status codes to display labels
        status_labels = {
            'OPEN': 'Open',
            'IN_PROGRESS': 'In Progress',
            'PENDING_VERIFICATION': 'Pending Verification',
            'CLOSED': 'Closed',
        }

        data = []
        for s in status_counts:
            data.append({
                'status': status_labels.get(s['status'], s['status']),
                'value': s['value'],
            })

        total = sum(d['value'] for d in data)

        return Response({
            'data': data,
            'total': total,
        })

    @extend_schema(
        parameters=[
            OpenApiParameter(name='limit', type=int, required=False, default=10, description='Max number of items'),
        ],
        responses={200: inline_serializer(
            name='InProcessActionsResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='in-process-actions')
    def in_process_actions(self, request):
        """
        Get list of active CAPAs for the actions table.

        Query params:
            limit (optional): Max number of items (default: 10)

        Response:
        {
            "data": [
                {
                    "id": "CAPA-2025-008",
                    "type": "CAPA",
                    "title": "Seal leak failures",
                    "assignee": "J. Gomez",
                    "due": "2025-12-18",
                    "status": "IN_PROGRESS"
                },
                ...
            ]
        }
        """
        limit = int(request.query_params.get('limit', 10))

        capas = self.qs_for_user(CAPA).filter(
            archived=False
        ).exclude(
            status='CLOSED'
        ).select_related(
            'assigned_to'
        ).order_by('due_date', '-created_at')[:limit]

        data = []
        for capa in capas:
            # Truncate problem statement for title
            title = capa.problem_statement[:60] + '...' if len(capa.problem_statement) > 60 else capa.problem_statement

            data.append({
                'id': capa.capa_number,
                'db_id': capa.id,
                'type': 'CAPA',
                'title': title,
                'assignee': capa.assigned_to.get_full_name() if capa.assigned_to else 'Unassigned',
                'due': capa.due_date.isoformat() if capa.due_date else None,
                'status': capa.status,
            })

        return Response({'data': data})

    @extend_schema(
        parameters=[
            OpenApiParameter(name='limit', type=int, required=False, default=10, description='Max number of items'),
            OpenApiParameter(name='days', type=int, required=False, default=14, description='Number of days to look back'),
        ],
        responses={200: inline_serializer(
            name='FailedInspectionsResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='failed-inspections')
    def failed_inspections(self, request):
        """
        Get recent failed quality inspections.

        Query params:
            limit (optional): Max number of items (default: 10)
            days (optional): Number of days to look back (default: 14)

        Response:
        {
            "data": [
                {
                    "id": 1,
                    "part": "PN-2025-1847-003",
                    "step": "Final Assembly",
                    "error_type": "Dimensional",
                    "inspector": "Chen",
                    "date": "Dec 14"
                },
                ...
            ]
        }
        """
        limit = int(request.query_params.get('limit', 10))
        days = int(request.query_params.get('days', 14))
        start_date = timezone.now() - timedelta(days=days)

        reports = self.qs_for_user(QualityReports).live().filter(
            status='FAIL',
            created_at__gte=start_date,
            archived=False,
        ).select_related(
            'part',
            'step',
            'detected_by',
        ).prefetch_related(
            'errors',
            'personnel_links__user',
        ).order_by('-created_at')[:limit]

        data = []
        for report in reports:
            # Get first error type
            error_types = [err.error_name for err in report.errors.all()]
            error_type = error_types[0] if error_types else 'Unknown'

            # The inspector is who detected it (or a receiving lot's inspector) — not
            # the first operator, which is who ran the job.
            inspector = report.primary_detector

            data.append({
                'id': report.id,
                'part': report.part.ERP_id if report.part else 'N/A',
                'part_id': report.part.id if report.part else None,
                'step': report.step.name if report.step else 'N/A',
                'error_type': error_type,
                'inspector': inspector.get_short_name() if inspector else 'N/A',
                'date': timezone.localtime(report.created_at).strftime('%b %d'),   # the plant's (request zone)
            })

        return Response({'data': data})

    @extend_schema(
        parameters=[
            OpenApiParameter(name='limit', type=int, required=False, default=10, description='Max number of items'),
        ],
        responses={200: inline_serializer(
            name='OpenDispositionsResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='open-dispositions')
    def open_dispositions(self, request):
        """
        Get open/pending dispositions.

        Query params:
            limit (optional): Max number of items (default: 10)

        Response:
        {
            "data": [
                {
                    "id": 1,
                    "part": "PN-2025-1847-003",
                    "disposition": "REWORK",
                    "reason": "Dim out of spec",
                    "assignee": "Rivera",
                    "created": "Dec 14"
                },
                ...
            ]
        }
        """
        limit = int(request.query_params.get('limit', 10))

        dispositions = self.qs_for_user(QuarantineDisposition).filter(
            archived=False,
        ).exclude(
            current_state='CLOSED'
        ).select_related(
            'part',
            'material_lot',
            'assigned_to',
            'ncr',
        ).order_by('-created_at')[:limit]

        data = []
        for disp in dispositions:
            data.append({
                'id': disp.id,
                # A lot's disposition names the lot; 'N/A' said nothing.
                'part': (disp.part.ERP_id if disp.part
                         else f"Lot {disp.material_lot.lot_number}" if disp.material_lot_id else '—'),
                'part_id': disp.part.id if disp.part else None,
                'disposition': disp.disposition_type or 'PENDING',
                'reason': _short(disp.ncr.description if disp.ncr_id else ''),
                'assignee': disp.assigned_to.get_short_name() if disp.assigned_to else 'Unassigned',
                'created': timezone.localtime(disp.created_at).strftime('%b %d'),   # the plant's (request zone)
                'status': disp.current_state,
            })

        return Response({'data': data})

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
            # The KPI cards sit directly above filtered content, so they follow
            # the same filters -- otherwise someone narrows to one part type,
            # reads "4.2%", and attributes a shop-wide number to that part.
            #
            # `defect_type` is applied to the FAILED count only, never to the
            # inspected count. Inspections are not tagged with a defect type;
            # narrowing the denominator to "inspections that had this defect"
            # would make every rate 100% by construction. Scoping filters
            # (process, part_type) apply to both sides.
            OpenApiParameter(name='defect_type', type=str, required=False,
                             description='Filter the failure count by error type name (does not narrow the inspected total)'),
            OpenApiParameter(name='process', type=str, required=False, description='Filter by step/process name'),
            OpenApiParameter(name='part_type', type=str, required=False, description='Filter by part type name'),
        ],
        responses={200: inline_serializer(
            name='QualityRatesResponse',
            fields={
                'scrap_rate': serializers.FloatField(),
                'rework_rate': serializers.FloatField(),
                'use_as_is_rate': serializers.FloatField(),
                'total_inspected': serializers.IntegerField(),
                'total_failed': serializers.IntegerField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='quality-rates')
    def quality_rates(self, request):
        """
        Get scrap and rework rates for the specified period.

        Query params:
            days (optional): Number of days to include (default: 30)

        Response:
        {
            "scrap_rate": 1.2,
            "rework_rate": 3.4,
            "use_as_is_rate": 0.8,
            "total_inspected": 500,
            "total_failed": 27
        }
        """
        days = int(request.query_params.get('days', 30))
        defect_type = request.query_params.get('defect_type')
        process = request.query_params.get('process')
        part_type = request.query_params.get('part_type')
        start_date = timezone.now() - timedelta(days=days)

        def _scope(qs):
            """Apply the scoping filters -- which inspections are in view.

            Deliberately excludes defect_type: see the note on the decorator.
            An inspection is not tagged with a defect type, so narrowing the
            denominator by one would leave only inspections that already had
            that defect and every rate would come out at 100%.
            """
            if process:
                qs = qs.filter(step__name__icontains=process)
            if part_type:
                qs = qs.filter(part__part_type__name__icontains=part_type)
            return qs

        # Total inspections in period
        total_inspected = _scope(self.qs_for_user(QualityReports).live().filter(
            created_at__gte=start_date,
            archived=False,
            customer_return_receipt__isnull=True,  # a return's receipt FAIL isn't this step's (2026-11-30)
        )).count()

        # Failed inspections that led to dispositions
        failed_qs = _scope(self.qs_for_user(QualityReports).live().filter(
            created_at__gte=start_date,
            status='FAIL',
            archived=False,
            customer_return_receipt__isnull=True,  # a return's receipt FAIL isn't this step's (2026-11-30)
        ))
        if defect_type:
            # distinct(): joining errors multiplies a report by its matching rows.
            failed_qs = failed_qs.filter(defects__error_type__error_name__icontains=defect_type,
                                         defects__is_correction=False).distinct()   # findings (F3)
        total_failed = failed_qs.count()

        # Disposition counts by type. Scoped through the related part/step on
        # the disposition's own quality reports so the rates match the counts
        # above rather than staying shop-wide.
        disposition_qs = self.qs_for_user(QuarantineDisposition).filter(
            created_at__gte=start_date,
            archived=False,
        ).exclude(
            # A customer return's decision is on its receipt FAIL — out of the inspected
            # count above, so out of the rates on it too (2026-11-30).
            quality_reports__customer_return_receipt__isnull=False,
        )
        if process:
            disposition_qs = disposition_qs.filter(
                quality_reports__step__name__icontains=process
            )
        if part_type:
            disposition_qs = disposition_qs.filter(
                part__part_type__name__icontains=part_type
            )
        if process or part_type:
            disposition_qs = disposition_qs.distinct()

        disposition_counts = disposition_qs.values('disposition_type').annotate(
            count=Count('id')
        )

        disp_by_type = {d['disposition_type']: d['count'] for d in disposition_counts}
        scrap_count = disp_by_type.get('SCRAP', 0)
        rework_count = disp_by_type.get('REWORK', 0)
        use_as_is_count = disp_by_type.get('USE_AS_IS', 0)

        # Calculate rates as percentage of total inspected
        scrap_rate = round((scrap_count / total_inspected * 100), 1) if total_inspected > 0 else 0
        rework_rate = round((rework_count / total_inspected * 100), 1) if total_inspected > 0 else 0
        use_as_is_rate = round((use_as_is_count / total_inspected * 100), 1) if total_inspected > 0 else 0

        return Response({
            'scrap_rate': scrap_rate,
            'rework_rate': rework_rate,
            'use_as_is_rate': use_as_is_rate,
            'total_inspected': total_inspected,
            'total_failed': total_failed,
        })

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
        ],
        responses={200: inline_serializer(
            name='NcrTrendResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
                'summary': serializers.DictField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='ncr-trend')
    def ncr_trend(self, request):
        """
        NCRs opened and closed per day. Both sides count NCRs — a failed load or a
        multi-part NCR is one, however many reports or decisions it holds.

        Query params:
            days (optional): Number of days to include (default: 30)

        Response:
        {
            "data": [
                {"date": "2025-01-01", "created": 3, "closed": 2, "net_open": 1},
                ...
            ],
            "summary": {
                "total_created": 45,
                "total_closed": 38,
                "net_change": 7
            }
        }
        """
        days = int(request.query_params.get('days', 30))
        tz = plant_tz(self.tenant)
        end_date = tenant_today(self.tenant)
        start_date = end_date - timedelta(days=days - 1)
        range_start = _day_start(start_date, tz)
        range_end = _day_start(end_date + timedelta(days=1), tz)

        # NCRs opened per day
        created_by_day = self.qs_for_user(NCR).filter(
            created_at__gte=range_start,
            created_at__lt=range_end,
            archived=False,
        ).annotate(
            date=TruncDate('created_at', tzinfo=tz)
        ).values('date').annotate(
            count=Count('id')
        )
        created_dict = {c['date']: c['count'] for c in created_by_day}

        # NCRs closed per day — when the last decision under each closed
        closed_by_day = self.qs_for_user(NCR).filter(
            closed_at__gte=range_start,
            closed_at__lt=range_end,
            state='CLOSED',
            archived=False,
        ).annotate(
            date=TruncDate('closed_at', tzinfo=tz)
        ).values('date').annotate(
            count=Count('id')
        )
        closed_dict = {c['date']: c['count'] for c in closed_by_day}

        # Build complete series
        data = []
        total_created = 0
        total_closed = 0
        current_date = start_date

        while current_date <= end_date:
            created = created_dict.get(current_date, 0)
            closed = closed_dict.get(current_date, 0)
            total_created += created
            total_closed += closed

            data.append({
                'date': current_date.isoformat(),
                'label': current_date.strftime('%b %d'),
                'created': created,
                'closed': closed,
                'net_open': created - closed,
            })
            current_date += timedelta(days=1)

        return Response({
            'data': data,
            'summary': {
                'total_created': total_created,
                'total_closed': total_closed,
                'net_change': total_created - total_closed,
            }
        })

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
        ],
        responses={200: inline_serializer(
            name='DispositionBreakdownResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
                'total': serializers.IntegerField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='disposition-breakdown')
    def disposition_breakdown(self, request):
        """
        Get disposition counts by type for pie/donut chart.

        Query params:
            days (optional): Number of days to include (default: 30)

        Response:
        {
            "data": [
                {"type": "Rework", "count": 15, "percentage": 45},
                {"type": "Scrap", "count": 8, "percentage": 24},
                {"type": "Use As-Is", "count": 10, "percentage": 31}
            ],
            "total": 33
        }
        """
        days = int(request.query_params.get('days', 30))
        start_date = timezone.now() - timedelta(days=days)

        # Count by disposition type
        type_counts = self.qs_for_user(QuarantineDisposition).filter(
            created_at__gte=start_date,
            archived=False,
        ).values('disposition_type').annotate(
            count=Count('id')
        ).order_by('-count')

        # The types are stored uppercase; these keys were lowercase, so every slice
        # showed its raw code ("USE_AS_IS").
        type_labels = {**dict(QuarantineDisposition.DISPOSITION_TYPES), '': 'Pending', None: 'Pending'}

        data = []
        total = 0
        for tc in type_counts:
            count = tc['count']
            total += count
            data.append({
                'type': type_labels.get(tc['disposition_type'], tc['disposition_type'] or 'Pending'),
                'count': count,
            })

        # Calculate percentages
        for d in data:
            d['percentage'] = round((d['count'] / total * 100)) if total > 0 else 0

        return Response({
            'data': data,
            'total': total,
        })

    @extend_schema(
        responses={200: inline_serializer(
            name='NcrAgingResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
                'avg_age_days': serializers.FloatField(),
                'overdue_count': serializers.IntegerField(),
                'open_count': serializers.IntegerField(
                    help_text="NCRs open now, whenever they were opened."),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='ncr-aging')
    def ncr_aging(self, request):
        """
        Get NCR aging buckets for currently open NCRs.

        Response:
        {
            "data": [
                {"bucket": "0-3 days", "count": 8},
                {"bucket": "4-7 days", "count": 5},
                {"bucket": "8-14 days", "count": 3},
                {"bucket": ">14 days", "count": 2}
            ],
            "avg_age_days": 5.2,
            "overdue_count": 2
        }
        """
        tz = plant_tz(self.tenant)
        today = tenant_today(self.tenant)

        # Open NCRs, by when each was opened
        open_dispositions = self.qs_for_user(NCR).filter(
            archived=False, state='OPEN',
        ).values_list('created_at', flat=True)

        # Calculate ages and bucket them
        buckets = {
            '0-3 days': 0,
            '4-7 days': 0,
            '8-14 days': 0,
            '>14 days': 0,
        }

        total_age = 0
        overdue_count = 0

        for created_at in open_dispositions:
            age = (today - created_at.astimezone(tz).date()).days
            total_age += age

            if age > 14:
                buckets['>14 days'] += 1
            elif age > 7:
                buckets['8-14 days'] += 1
            elif age > 3:
                buckets['4-7 days'] += 1
            else:
                buckets['0-3 days'] += 1

            if age > 7:  # Consider >7 days as overdue
                overdue_count += 1

        count = len(open_dispositions)
        avg_age = round(total_age / count, 1) if count > 0 else 0

        data = [{'bucket': k, 'count': v} for k, v in buckets.items()]

        return Response({
            'data': data,
            'avg_age_days': avg_age,
            'overdue_count': overdue_count,
            'open_count': count,
        })

    @extend_schema(
        responses={200: inline_serializer(
            name='NeedsAttentionResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='needs-attention')
    def needs_attention(self, request):
        """
        Get priority items that need attention for the overview dashboard.

        Response:
        {
            "data": [
                {
                    "type": "ncr",
                    "message": "NCRs open > 7 days",
                    "count": 3,
                    "severity": "high",
                    "link": "/quality/ncrs",
                    "linkParams": {"aging": "overdue"}
                },
                ...
            ]
        }
        """
        tz = plant_tz(self.tenant)
        today = tenant_today(self.tenant)
        data = []

        # 1. NCRs open > 7 days
        ncr_cutoff = _day_start(today - timedelta(days=7), tz)
        old_ncrs = self.qs_for_user(NCR).filter(
            archived=False, state='OPEN', created_at__lt=ncr_cutoff,
        ).count()

        if old_ncrs > 0:
            data.append({
                'type': 'ncr',
                'message': 'NCRs open > 7 days',
                'count': old_ncrs,
                'severity': 'high' if old_ncrs > 5 else 'medium',
                'link': '/quality/ncrs',
                # The same filter the count used: the list shows exactly these.
                'linkParams': {'state': 'OPEN', 'created_at__lt': ncr_cutoff.isoformat()},
            })

        # 2. Overdue CAPAs
        overdue_capas = self.qs_for_user(CAPA).filter(
            archived=False,
            due_date__lt=today,
        ).exclude(
            status='CLOSED'
        ).count()

        if overdue_capas > 0:
            data.append({
                'type': 'capa',
                'message': 'CAPAs past due date',
                'count': overdue_capas,
                'severity': 'critical' if overdue_capas > 3 else 'high',
                'link': '/quality/capas',
                'linkParams': {'status': 'overdue'},
            })

        # 3. Dispositions awaiting decision
        # Undecided is a blank type (the column isn't null), so null alone counted none.
        pending_dispositions = self.qs_for_user(QuarantineDisposition).filter(
            Q(disposition_type__isnull=True) | Q(disposition_type=''),
            archived=False,
        ).exclude(
            current_state='CLOSED'
        ).count()

        if pending_dispositions > 0:
            data.append({
                'type': 'disposition',
                'message': 'Awaiting disposition decision',
                'count': pending_dispositions,
                'severity': 'medium',
                'link': '/production/dispositions',
                'linkParams': {'status': 'PENDING'},
            })

        # 4. Parts in quarantine
        quarantine_parts = _quarantined_parts(self.qs_for_user(Parts)).count()

        if quarantine_parts > 0:
            data.append({
                'type': 'quarantine',
                'message': 'Parts in quarantine',
                'count': quarantine_parts,
                'severity': 'low',
                'link': '/production/dispositions',
            })

        # 5. CAPAs pending verification
        pending_verification = self.qs_for_user(CAPA).filter(
            archived=False,
            status='PENDING_VERIFICATION',
        ).count()

        if pending_verification > 0:
            data.append({
                'type': 'verification',
                'message': 'CAPAs pending verification',
                'count': pending_verification,
                'severity': 'low',
                'link': '/quality/capas',
                'linkParams': {'status': 'PENDING_VERIFICATION'},
            })

        # 6. Whole-lot rejects requested at receiving — a decision waiting on whoever
        # holds reject_whole_lot. One item per lot: each is its own decision.
        from Tracker.services.qms.lot_reject import (
            HOLD_WHOLE_LOT_REJECT_REQUESTED, can_reject_whole_lot)
        if can_reject_whole_lot(request.user):
            requested = (self.qs_for_user(MaterialLot)
                         # Still held on it: a decided lot whose hold list kept the code
                         # isn't waiting on anyone (is_whole_lot_request_open's rule).
                         .filter(archived=False, status='QUARANTINE',
                                 hold_reasons__contains=[HOLD_WHOLE_LOT_REJECT_REQUESTED])
                         .select_related('supplier').order_by('updated_at'))
            for lot in requested:
                qty = f"{lot.quantity_remaining.normalize():f} {lot.unit_of_measure}".strip()
                who = f", {lot.supplier.name}" if lot.supplier_id else ""
                data.append({
                    'type': 'whole_lot_reject',
                    'message': f"Whole-lot reject requested: {lot.lot_number} ({qty}{who})",
                    'count': 1,
                    'severity': 'high',
                    'link': f"/production/material-lots/{lot.id}",
                })

        # 7. Customer units waiting on the customer's answer to repairs that aren't
        # pre-approved — work stopped until someone records it.
        from Tracker.models import Core
        for core in (self.qs_for_user(Core).filter(archived=False, status='AWAITING_AUTHORISATION')
                     .select_related('customer').order_by('updated_at')[:10]):
            who = f" ({core.customer.name})" if core.customer_id else ""
            data.append({
                'type': 'core_authorisation',
                'message': f"Awaiting customer authorisation: {core.core_number}{who}",
                'count': 1,
                'severity': 'medium',
                'link': f"/reman/cores/{core.id}",
            })

        # 8. Findings waiting on a lead: a component found worse during rebuild, proposed
        # but not decided. The unit holds at its check until someone applies or dismisses
        # it, and nothing else says so — the lead only heard if the operator told them.
        # Shown to whoever can decide one (accept_component, as apply_finding requires).
        if request.user.has_tenant_perm('accept_component'):
            from Tracker.models import HarvestedComponent
            waiting = (self.qs_for_user(HarvestedComponent)
                       .filter(archived=False, is_scrapped=False).exclude(proposed_grade='')
                       .values('core_id', 'core__core_number')
                       .annotate(n=Count('id')).order_by('core__core_number')[:10])
            for row in waiting:
                data.append({
                    'type': 'rebuild_finding',
                    'message': (f"Finding to decide: {row['core__core_number']}"
                                + (f" ({row['n']} components)" if row['n'] > 1 else "")),
                    'count': row['n'],
                    'severity': 'high',
                    'link': f"/reman/cores/{row['core_id']}/rebuild",
                })

        # Sort by severity
        severity_order = {'critical': 0, 'high': 1, 'medium': 2, 'low': 3}
        data.sort(key=lambda x: severity_order.get(x['severity'], 4))

        return Response({'data': data})

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
            OpenApiParameter(name='limit', type=int, required=False, default=10, description='Max number of processes'),
            # Cross-facet, mirroring defect-pareto: this breakdown is the
            # `process` axis and sets that filter, so it does not filter by
            # process -- but it does respect the other two.
            OpenApiParameter(name='defect_type', type=str, required=False, description='Filter by error type name'),
            OpenApiParameter(name='part_type', type=str, required=False, description='Filter by part type name'),
        ],
        responses={200: inline_serializer(
            name='DefectsByProcessResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
                'total': serializers.IntegerField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='defects-by-process')
    def defects_by_process(self, request):
        """
        Get defect counts grouped by process step.

        Query params:
            days (optional): Number of days to include (default: 30)
            limit (optional): Max number of processes (default: 10)

        Response:
        {
            "data": [
                {"process_name": "Final Assembly", "count": 18},
                {"process_name": "Machining", "count": 12},
                ...
            ],
            "total": 54
        }
        """
        days = int(request.query_params.get('days', 30))
        limit = int(request.query_params.get('limit', 10))
        defect_type = request.query_params.get('defect_type')
        part_type = request.query_params.get('part_type')
        start_date = timezone.now() - timedelta(days=days)

        # Count failed reports by step
        step_qs = self.qs_for_user(QualityReports).live().filter(
            created_at__gte=start_date,
            status='FAIL',
            archived=False,
            step__isnull=False,
            customer_return_receipt__isnull=True,  # a return's receipt FAIL isn't this step's (2026-11-30)
        )
        if defect_type:
            # A finding of that type — not a rework's correction of it (F3); one filter()
            # so both conditions are on the same defect row.
            step_qs = step_qs.filter(defects__error_type__error_name__icontains=defect_type,
                                     defects__is_correction=False)
        if part_type:
            step_qs = step_qs.filter(part__part_type__name__icontains=part_type)

        step_counts = step_qs.values(
            'step__name'
        ).annotate(
            # distinct=True because filtering on `defects__` joins the defect rows:
            # a report with three matching defects would otherwise count as three.
            count=Count('id', distinct=True)
        ).order_by('-count')[:limit]

        data = []
        total = 0
        for sc in step_counts:
            data.append({
                'process_name': sc['step__name'] or 'Unknown',
                'count': sc['count'],
            })
            total += sc['count']

        return Response({
            'data': data,
            'total': total,
        })

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
            OpenApiParameter(name='min_occurrences', type=int, required=False, default=3, description='Min occurrences to be considered repeat'),
            OpenApiParameter(name='limit', type=int, required=False, default=10, description='Max number of items'),
        ],
        responses={200: inline_serializer(
            name='RepeatDefectsResponse',
            fields={
                'data': inline_serializer(
                    name='RepeatDefectItem',
                    fields={
                        'error_type': serializers.CharField(),
                        'count': serializers.IntegerField(),
                        'part_types_affected': serializers.ListField(child=serializers.CharField()),
                        # Step names, despite the key.
                        'processes_affected': serializers.ListField(child=serializers.CharField()),
                    },
                    many=True,
                ),
                'total_repeat_count': serializers.IntegerField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='repeat-defects')
    def repeat_defects(self, request):
        """
        Get recurring defects (same error type appearing multiple times).

        Query params:
            days (optional): Number of days to include (default: 30)
            min_occurrences (optional): Min occurrences to be considered repeat (default: 3)
            limit (optional): Max number of items (default: 10)

        Response:
        {
            "data": [
                {
                    "error_type": "Dimensional",
                    "count": 12,
                    "part_types_affected": ["Bracket", "Housing"],
                    "processes_affected": ["Machining", "Assembly"]
                },
                ...
            ],
            "total_repeat_count": 28
        }
        """
        days = int(request.query_params.get('days', 30))
        min_occurrences = int(request.query_params.get('min_occurrences', 3))
        limit = int(request.query_params.get('limit', 10))
        start_date = timezone.now() - timedelta(days=days)

        # Get error types with counts >= min_occurrences
        # Path: QualityErrorsList -> report_instances (QualityReportDefect) -> report (QualityReports)
        repeat_errors = self.qs_for_user(QualityErrorsList).filter(
            report_instances__report__created_at__gte=start_date,
            report_instances__report__status='FAIL',
            # Live reports only (QualityReportsQuerySet.live), through the link.
            report_instances__report__archived=False,
            report_instances__report__superseded_at__isnull=True,
            report_instances__is_correction=False,   # corrections aren't findings (F3)
            archived=False,
        ).annotate(
            count=Count('report_instances')
        ).filter(
            count__gte=min_occurrences
        ).order_by('-count')[:limit]

        data = []
        total_repeat = 0

        for error in repeat_errors:
            # Get related part types and processes
            # Path: QualityReports -> defects (QualityReportDefect) -> error_type (QualityErrorsList)
            related_reports = self.qs_for_user(QualityReports).live().filter(
                defects__error_type=error,
                defects__is_correction=False,
                created_at__gte=start_date,
                status='FAIL',
            ).select_related('part__part_type', 'step')

            part_types = set()
            processes = set()
            for r in related_reports:
                if r.part and r.part.part_type:
                    part_types.add(r.part.part_type.name)
                if r.step:
                    processes.add(r.step.name)

            data.append({
                'error_type': error.error_name or 'Unknown',
                'count': error.count,
                'part_types_affected': list(part_types)[:5],
                'processes_affected': list(processes)[:5],
            })
            total_repeat += error.count

        return Response({
            'data': data,
            'total_repeat_count': total_repeat,
        })

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
            OpenApiParameter(name='defect_type', type=str, required=False, description='Filter by error type name'),
            OpenApiParameter(name='process', type=str, required=False, description='Filter by step/process name'),
            OpenApiParameter(name='part_type', type=str, required=False, description='Filter by part type name'),
            OpenApiParameter(name='limit', type=int, required=False, default=50, description='Max number of records'),
            OpenApiParameter(name='offset', type=int, required=False, default=0, description='Pagination offset'),
        ],
        responses={200: inline_serializer(
            name='DefectRecordsResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
                'total': serializers.IntegerField(),
                'filters_applied': serializers.DictField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='defect-records')
    def defect_records(self, request):
        """
        Get filtered defect (failed quality report) records for drill-down table.

        Query params:
            days (optional): Number of days to include (default: 30)
            defect_type (optional): Filter by error type name
            process (optional): Filter by step/process name
            part_type (optional): Filter by part type name
            limit (optional): Max number of records (default: 50)
            offset (optional): Pagination offset (default: 0)

        Response:
        {
            "data": [
                {
                    "id": 123,
                    "part_erp_id": "CRI-0042",
                    "part_id": 456,
                    "part_type": "Common Rail Injector",
                    "part_type_id": 1,
                    "step": "Flow Testing",
                    "step_id": 5,
                    "error_types": ["Dimensional", "Surface"],
                    "inspector": "J. Smith",
                    "date": "2025-01-02",
                    "date_formatted": "Jan 02",
                    "order": "ORD-2501-003",
                    "order_id": 789,
                    "work_order": "WO-2501-CRI-01",
                    "work_order_id": 101,
                    "disposition_status": "OPEN",
                    "disposition_type": "REWORK",
                    "description": "Flow rate below specification..."
                },
                ...
            ],
            "total": 127,
            "filters_applied": {
                "defect_type": "Dimensional",
                "process": null,
                "part_type": null,
                "days": 30
            }
        }
        """
        days = int(request.query_params.get('days', 30))
        limit = int(request.query_params.get('limit', 50))
        offset = int(request.query_params.get('offset', 0))
        defect_type = request.query_params.get('defect_type')
        process = request.query_params.get('process')
        part_type = request.query_params.get('part_type')

        queryset = self._defect_records_queryset(request)

        # Get total before pagination
        total = queryset.count()

        # Apply pagination
        queryset = queryset.distinct()[offset:offset + limit]

        tz = plant_tz()
        data = [self._defect_record_row(report, tz) for report in queryset]

        return Response({
            'data': data,
            'total': total,
            'filters_applied': {
                'defect_type': defect_type,
                'process': process,
                'part_type': part_type,
                'days': days,
            }
        })

    def _defect_records_queryset(self, request):
        """Failed quality reports matching the Defect Records filters (days,
        defect_type, process, part_type), newest first — shared by the table and its
        export so the two can't disagree."""
        days = int(request.query_params.get('days', 30))
        defect_type = request.query_params.get('defect_type')
        process = request.query_params.get('process')
        part_type = request.query_params.get('part_type')

        start_date = timezone.now() - timedelta(days=days)

        # Base query: failed quality reports
        queryset = self.qs_for_user(QualityReports).live().filter(
            created_at__gte=start_date,
            status='FAIL',
            archived=False,
        ).select_related(
            'part',
            'part__part_type',
            'part__order',
            'part__work_order',
            'step',
            'detected_by',
            'ncr',
        ).prefetch_related(
            'errors',
            'personnel_links__user',
            'dispositions',
        ).order_by('-created_at')

        # Apply filters
        if defect_type:
            # A finding of that type, not a rework's correction of it (F3).
            queryset = queryset.filter(defects__error_type__error_name__icontains=defect_type,
                                       defects__is_correction=False)

        if process:
            queryset = queryset.filter(step__name__icontains=process)

        if part_type:
            queryset = queryset.filter(part__part_type__name__icontains=part_type)

        return queryset

    @staticmethod
    def _defect_record_row(report, tz=None) -> dict:
        """One Defect Records row for a failed quality report. `tz` is the plant's
        (`plant_tz`): its date is the plant's day, not UTC's."""
        at = report.created_at.astimezone(tz or plant_tz(report.tenant_id))
        error_types = [err.error_name for err in report.errors.all() if err.error_name]
        # The inspector is who detected it, not the first operator (who ran the job).
        inspector = report.primary_detector

        # Get disposition info if exists
        disposition = report.dispositions.first()
        disposition_status = disposition.current_state if disposition else None
        disposition_type = disposition.disposition_type if disposition else None

        return {
                'id': report.id,
                'part_erp_id': report.part.ERP_id if report.part else 'N/A',
                'part_id': report.part.id if report.part else None,
                'part_type': report.part.part_type.name if report.part and report.part.part_type else 'N/A',
                'part_type_id': report.part.part_type.id if report.part and report.part.part_type else None,
                'step': report.step.name if report.step else 'N/A',
                'step_id': report.step.id if report.step else None,
                'error_types': error_types,
                'inspector': inspector.get_full_name() if inspector else 'N/A',
                'date': at.date().isoformat(),
                'date_formatted': at.strftime('%b %d'),
                'order': report.part.order.name if report.part and report.part.order else 'N/A',
                'order_id': report.part.order.id if report.part and report.part.order else None,
                'work_order': report.part.work_order.ERP_id if report.part and report.part.work_order else 'N/A',
                'work_order_id': report.part.work_order.id if report.part and report.part.work_order else None,
                'disposition_status': disposition_status,
                'disposition_type': disposition_type,
                'ncr_id': report.ncr_id,
                'ncr_number': report.ncr.ncr_number if report.ncr_id else None,
                'description': report.description[:100] + '...' if report.description and len(report.description) > 100 else (report.description or ''),
        }

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30),
            OpenApiParameter(name='defect_type', type=str, required=False),
            OpenApiParameter(name='process', type=str, required=False),
            OpenApiParameter(name='part_type', type=str, required=False),
        ],
        responses={(200, 'text/csv'): OpenApiTypes.BINARY},
        description="Every Defect Records row matching the filters, as CSV (the table "
                    "loads 100). Needs export_data; refused past the export row limit. "
                    "Logged as a bulk export.",
    )
    @action(detail=False, methods=['get'], url_path='defect-records-export')
    def defect_records_export(self, request):
        import csv
        import io
        from django.http import HttpResponse
        from rest_framework.exceptions import PermissionDenied, ValidationError
        from Tracker.services.core.access_log import record_access
        from Tracker.services.spreadsheet_safety import csv_safe
        from Tracker.throttling import get_client_ip
        from Tracker.viewsets.mixins.data_export import MAX_EXPORT_ROWS

        if not request.user.has_tenant_perm('export_data'):
            raise PermissionDenied("Exporting needs the export data permission.")
        queryset = self._defect_records_queryset(request).distinct()
        row_count = queryset.count()
        if row_count > MAX_EXPORT_ROWS:
            raise ValidationError({'detail': (
                f"{row_count:,} rows is more than one export returns ({MAX_EXPORT_ROWS:,}). "
                "Filter the list first, then export.")})

        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Part", "Part Type", "Process", "Defect Types", "Date", "Inspector",
                         "Order", "Work Order", "NCR", "Disposition"])
        tz = plant_tz()
        for report in queryset:
            r = self._defect_record_row(report, tz)
            writer.writerow([csv_safe(v) for v in (
                r['part_erp_id'], r['part_type'], r['step'], "; ".join(r['error_types']), r['date'],
                r['inspector'], r['order'], r['work_order'], r['ncr_number'] or "",
                r['disposition_type'] or "Pending")])
        from Tracker.services.core.clock import tenant_today
        filename = f"defects-{tenant_today(self.tenant).isoformat()}.csv"
        response = HttpResponse(out.getvalue().encode('utf-8-sig'), content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        record_access(
            obj=QualityReports, user=request.user, action_type='bulk_export',
            object_repr=f'Export csv: Defect records ({row_count} rows)',
            remote_addr=get_client_ip(request),
            payload={'model': 'QualityReports', 'export_format': 'csv', 'row_count': row_count,
                     'filename': filename, 'filters': {k: request.query_params.get(k) for k in
                                                       ('days', 'defect_type', 'process', 'part_type')}},
        )
        return response

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
        ],
        responses={200: inline_serializer(
            name='FilterOptionsResponse',
            fields={
                'defect_types': serializers.ListField(child=serializers.DictField()),
                'processes': serializers.ListField(child=serializers.DictField()),
                'part_types': serializers.ListField(child=serializers.DictField()),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='filter-options')
    def filter_options(self, request):
        """
        Get available filter options for defect analysis drill-down.
        Returns lists of defect types, processes, and part types that have defects.

        Query params:
            days (optional): Number of days to include (default: 30)

        Response:
        {
            "defect_types": [
                {"value": "Dimensional", "label": "Dimensional", "count": 45},
                ...
            ],
            "processes": [
                {"value": "Flow Testing", "label": "Flow Testing", "count": 32},
                ...
            ],
            "part_types": [
                {"value": "Common Rail Injector", "label": "Common Rail Injector", "count": 28},
                ...
            ]
        }
        """
        days = int(request.query_params.get('days', 30))
        start_date = timezone.now() - timedelta(days=days)

        # Base filter for failed reports in period
        # Path: QualityErrorsList -> report_instances (QualityReportDefect) -> report (QualityReports)
        base_filter = Q(
            report_instances__report__created_at__gte=start_date,
            report_instances__report__status='FAIL',
            report_instances__report__archived=False,
            report_instances__report__superseded_at__isnull=True,   # live reports only
            report_instances__is_correction=False,   # corrections aren't findings (F3)
        )

        # Defect types with counts
        defect_types = self.qs_for_user(QualityErrorsList).filter(
            base_filter,
            archived=False,
        ).values('error_name').annotate(
            count=Count('report_instances')
        ).order_by('-count')

        defect_type_options = [
            {'value': d['error_name'], 'label': d['error_name'] or 'Unknown', 'count': d['count']}
            for d in defect_types if d['error_name']
        ]

        # Processes (steps) with defect counts
        process_counts = self.qs_for_user(QualityReports).live().filter(
            created_at__gte=start_date,
            status='FAIL',
            archived=False,
            step__isnull=False,
        ).values('step__name', 'step__id').annotate(
            count=Count('id')
        ).order_by('-count')

        process_options = [
            {'value': p['step__name'], 'label': p['step__name'], 'count': p['count']}
            for p in process_counts if p['step__name']
        ]

        # Part types with defect counts
        part_type_counts = self.qs_for_user(QualityReports).live().filter(
            created_at__gte=start_date,
            status='FAIL',
            archived=False,
            part__part_type__isnull=False,
        ).values('part__part_type__name', 'part__part_type__id').annotate(
            count=Count('id')
        ).order_by('-count')

        part_type_options = [
            {'value': pt['part__part_type__name'], 'label': pt['part__part_type__name'], 'count': pt['count']}
            for pt in part_type_counts if pt['part__part_type__name']
        ]

        return Response({
            'defect_types': defect_type_options,
            'processes': process_options,
            'part_types': part_type_options,
        })

    @extend_schema(
        parameters=[
            OpenApiParameter(name='days', type=int, required=False, default=30, description='Number of days to include'),
            # Same three filters defect-records takes, with the same matching,
            # so the chart and the table underneath it always describe the same
            # set of defects. Without them the chart ignored every selection:
            # picking a part type re-filtered the table while the trend above it
            # carried on showing the unfiltered shop.
            OpenApiParameter(name='defect_type', type=str, required=False, description='Filter by error type name'),
            OpenApiParameter(name='process', type=str, required=False, description='Filter by step/process name'),
            OpenApiParameter(name='part_type', type=str, required=False, description='Filter by part type name'),
        ],
        responses={200: inline_serializer(
            name='DefectTrendResponse',
            fields={
                'data': serializers.ListField(child=serializers.DictField()),
                'summary': serializers.DictField(),
            }
        )}
    )
    @action(detail=False, methods=['get'], url_path='defect-trend')
    def defect_trend(self, request):
        """
        Get defect count trend over time.

        Query params:
            days (optional): Number of days to include (default: 30)

        Response:
        {
            "data": [
                {"date": "2025-01-01", "label": "Jan 1", "count": 5, "ts": 1704067200000},
                ...
            ],
            "summary": {
                "total": 127,
                "daily_avg": 4.2,
                "trend_direction": "down",
                "trend_change": -12.5
            }
        }
        """
        days = int(request.query_params.get('days', 30))
        defect_type = request.query_params.get('defect_type')
        process = request.query_params.get('process')
        part_type = request.query_params.get('part_type')
        tz = plant_tz(self.tenant)
        end_date = tenant_today(self.tenant)
        start_date = end_date - timedelta(days=days - 1)

        # Get daily defect counts
        trend_qs = self.qs_for_user(QualityReports).live().filter(
            created_at__gte=_day_start(start_date, tz),
            created_at__lt=_day_start(end_date + timedelta(days=1), tz),
            status='FAIL',
            archived=False,
        )

        # Identical matching to defect-records, so the chart and the table
        # below it never disagree about what is being counted.
        if defect_type:
            trend_qs = trend_qs.filter(defects__error_type__error_name__icontains=defect_type,
                                       defects__is_correction=False)   # findings (F3)
        if process:
            trend_qs = trend_qs.filter(step__name__icontains=process)
        if part_type:
            trend_qs = trend_qs.filter(part__part_type__name__icontains=part_type)

        # distinct() matters once errors (m2m) is joined: a report with two
        # matching error rows would otherwise be counted twice for that day.
        daily_counts = trend_qs.annotate(
            date=TruncDate('created_at', tzinfo=tz)
        ).values('date').annotate(
            count=Count('id', distinct=True)
        ).order_by('date')

        counts_by_date = {c['date']: c['count'] for c in daily_counts}

        # Build complete series
        data = []
        total = 0
        first_half_total = 0
        second_half_total = 0
        midpoint = days // 2
        day_tz = plant_tz()
        current_date = start_date
        day_index = 0

        while current_date <= end_date:
            count = counts_by_date.get(current_date, 0)
            total += count

            if day_index < midpoint:
                first_half_total += count
            else:
                second_half_total += count

            data.append({
                'date': current_date.isoformat(),
                'label': current_date.strftime('%b %d'),
                'count': count,
                # The plant's midnight: naive, .timestamp() read it in the machine's zone.
                'ts': int(timezone.datetime.combine(current_date, timezone.datetime.min.time(),
                                                    tzinfo=day_tz).timestamp() * 1000),
            })
            current_date += timedelta(days=1)
            day_index += 1

        # Calculate trend
        daily_avg = round(total / days, 1) if days > 0 else 0

        # Compare first half to second half for trend
        if first_half_total > 0:
            trend_change = round(((second_half_total - first_half_total) / first_half_total) * 100, 1)
        else:
            trend_change = 0 if second_half_total == 0 else 100

        if trend_change > 5:
            trend_direction = 'up'
        elif trend_change < -5:
            trend_direction = 'down'
        else:
            trend_direction = 'flat'

        return Response({
            'data': data,
            'summary': {
                'total': total,
                'daily_avg': daily_avg,
                'trend_direction': trend_direction,
                'trend_change': trend_change,
            }
        })

