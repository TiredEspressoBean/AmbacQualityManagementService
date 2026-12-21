"""
Report Generation ViewSets

API endpoints for generating and managing Typst-based PDF reports.

Endpoints:
    POST /api/reports/generate/   — queue async generation, email result
    POST /api/reports/download/   — generate synchronously, return PDF bytes
    GET  /api/reports/history/    — list the user's generated reports
    GET  /api/reports/types/      — list registered report types
"""
from __future__ import annotations

import concurrent.futures
import logging

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from drf_spectacular.utils import extend_schema, extend_schema_field, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response

from Tracker.permissions import TenantAccessPermission
from Tracker.models import GeneratedReport
from Tracker.reports.services.pdf_generator import (
    PdfGenerator,
    ReportParamError,
)
from Tracker.reports.services.registry import (
    UnknownReportError,
    get_all_adapters,
)
from Tracker.reports.tasks import generate_and_email_report
from Tracker.utils.tenant_context import tenant_context

logger = logging.getLogger(__name__)


# Timeout for synchronous /download/ compiles. Matches the soft
# time limit on RetryableTypstTask so both paths fail uniformly.
SYNC_COMPILE_TIMEOUT_SECONDS = 30


# ---------------------------------------------------------------------------
# Request/response serializers
# ---------------------------------------------------------------------------


class GenerateReportSerializer(serializers.Serializer):
    """
    Top-level shape: {report_type, params}.

    Per-adapter param validation happens inside PdfGenerator via the
    adapter's `param_serializer_class`. We do NOT repeat that here —
    this serializer just ensures the top-level envelope is well-formed.
    """

    report_type = serializers.CharField(
        help_text="Registry key of the report to generate (e.g. 'cert_of_conformance')."
    )
    params = serializers.DictField(
        required=False,
        default=dict,
        help_text="Parameters specific to the report_type. Validated by the adapter.",
    )


class GeneratedReportSerializer(serializers.ModelSerializer):
    """Serializer for GeneratedReport audit records."""

    generated_by_name = serializers.SerializerMethodField()
    document_url = serializers.SerializerMethodField()

    class Meta:
        model = GeneratedReport
        fields = [
            "id",
            "report_type",
            "generated_by",
            "generated_by_name",
            "generated_at",
            "parameters",
            "document",
            "document_url",
            "emailed_to",
            "emailed_at",
            "status",
            "error_message",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_generated_by_name(self, obj):
        if obj.generated_by:
            return obj.generated_by.get_full_name()
        return None

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_document_url(self, obj):
        if obj.document and obj.document.file:
            request = self.context.get("request")
            if request:
                return request.build_absolute_uri(obj.document.file.url)
            return obj.document.file.url
        return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _request_tenant_id(request):
    """The tenant this request is in (TenantMiddleware's `request.tenant`) as a string,
    falling back to the user's home tenant outside the middleware."""
    tenant = getattr(request, "tenant", None) or getattr(request.user, "_current_tenant", None)
    tid = getattr(tenant, "id", None) or getattr(request.user, "tenant_id", None)
    return str(tid) if tid else None


def _error_response(message: str, status_code: int, **extra) -> Response:
    """
    Return a JSON error response. Verbosity is gated on settings.DEBUG:
    in dev the full message is returned; in production the message is
    replaced with a generic string but the full details are logged.
    """
    if settings.DEBUG:
        payload = {"error": message, **extra}
    else:
        payload = {"error": "PDF generation failed. Check server logs for details."}
    return Response(payload, status=status_code)


# ---------------------------------------------------------------------------
# ViewSet
# ---------------------------------------------------------------------------


class CanExportReports(BasePermission):
    """Reports are internal work-product (BOMs, travelers, labor hours, buy
    lists). Tenant *membership* alone is not enough — customer-portal accounts
    are tenant members too, and the adapters scope their queries by tenant, not
    by the requesting user's row visibility. Gate on the staff export perm
    (`export_data`, granted via STAFF_VIEW_PERMISSIONS; absent from the
    Customer preset)."""

    message = "You don't have permission to generate reports."

    def has_permission(self, request, view):
        u = request.user
        if not (u and u.is_authenticated):
            return False
        if u.is_superuser or getattr(u, "is_staff", False):
            return True
        return u.has_tenant_perm("export_data")


class ReportViewSet(viewsets.GenericViewSet):
    """
    API surface for Typst-based PDF reports.
    """

    permission_classes = [IsAuthenticated, TenantAccessPermission, CanExportReports]
    queryset = GeneratedReport.unscoped.none()  # drf-spectacular schema

    # ---- Async path ------------------------------------------------------

    @extend_schema(
        request=GenerateReportSerializer,
        responses={202: inline_serializer(
            name="GenerateReportResponse",
            fields={
                "message": serializers.CharField(),
                "task_id": serializers.CharField(),
            },
        )},
    )
    @action(detail=False, methods=["post"], url_path="generate")
    def generate(self, request):
        """
        Queue a Celery task to generate the report and email it to the
        requesting user. Responds 202 immediately.
        """
        envelope = GenerateReportSerializer(data=request.data)
        envelope.is_valid(raise_exception=True)

        report_type = envelope.validated_data["report_type"]
        params = envelope.validated_data.get("params") or {}

        # Dispatch after commit so a rolled-back request doesn't leave an
        # orphan task. ATOMIC_REQUESTS wraps every request in a transaction.
        user_id = request.user.id
        user_email = request.user.email
        # The REQUEST's tenant (TenantMiddleware), not the user's home one: a user
        # switched into another tenant got a 500 on an ID report, or the home tenant's
        # data on a tenant-wide one (reports hunt 2a, K6).
        tenant_id = _request_tenant_id(request)
        transaction.on_commit(lambda: generate_and_email_report.delay(
            user_id=user_id,
            user_email=user_email,
            report_type=report_type,
            params=params,
            tenant_id=tenant_id,
        ))

        # Recorded at request time, not on delivery: this is the point the user
        # asked for the data, and it is the only point still inside the request
        # where we know who asked. The Celery task that actually builds and
        # sends it has no request context.
        #
        # Note this path mails the PDF out, so the access record is also the
        # record of CUI leaving the application boundary -- worth more than the
        # download path, not less.
        from Tracker.services.core.access_log import record_access
        from Tracker.throttling import get_client_ip

        record_access(
            obj=GeneratedReport,
            user=request.user,
            action_type='report_email_requested',
            object_repr=f'Report emailed: {report_type}',
            remote_addr=get_client_ip(request),
            payload={
                'report_type': report_type,
                'params': params,
                'delivered_to': user_email,
            },
        )

        return Response(
            {
                "message": "Report is being generated. You'll receive an email shortly.",
            },
            status=status.HTTP_202_ACCEPTED,
        )

    # ---- Sync path -------------------------------------------------------

    @extend_schema(request=GenerateReportSerializer, responses={200: bytes})
    @action(detail=False, methods=["post"], url_path="download")
    def download(self, request):
        """
        Compile synchronously and return PDF bytes as an attachment.

        A hard timeout is enforced via concurrent.futures. If the
        compile exceeds SYNC_COMPILE_TIMEOUT_SECONDS, the worker thread
        is abandoned (Python cannot kill threads forcibly) — the request
        returns 504 and memory is reclaimed on gunicorn worker rotation.
        """
        envelope = GenerateReportSerializer(data=request.data)
        envelope.is_valid(raise_exception=True)

        report_type = envelope.validated_data["report_type"]
        params = envelope.validated_data.get("params") or {}

        generator = PdfGenerator()

        # ContextVars (incl. the tenant-scoping one set by TenantMiddleware)
        # don't propagate to ThreadPoolExecutor workers automatically. Capture
        # tenant_id here in the request thread and re-enter tenant_context()
        # inside the worker so SecureManager queries inside build_context()
        # have the tenant set.
        # The request's tenant, not the user's home one (K6).
        tenant = getattr(request, "tenant", None)
        tenant_id = _request_tenant_id(request)

        def _compile():
            with tenant_context(tenant_id):
                return generator.generate(report_type, params, request.user, tenant=tenant)

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(_compile)
                pdf_bytes = future.result(timeout=SYNC_COMPILE_TIMEOUT_SECONDS)
        except UnknownReportError as exc:
            return _error_response(str(exc), status.HTTP_400_BAD_REQUEST)
        except ReportParamError as exc:
            logger.warning(
                "Param validation failed for %s: %s", report_type, exc.errors
            )
            return _error_response(
                str(exc), status.HTTP_400_BAD_REQUEST,
                params_errors=exc.errors,
            )
        except concurrent.futures.TimeoutError:
            logger.error(
                "Sync PDF compile timed out after %ds for %s",
                SYNC_COMPILE_TIMEOUT_SECONDS, report_type,
            )
            return _error_response(
                f"PDF generation exceeded the {SYNC_COMPILE_TIMEOUT_SECONDS}s "
                f"sync limit. Use /api/reports/generate/ for long reports.",
                status.HTTP_504_GATEWAY_TIMEOUT,
            )
        except Exception as exc:
            logger.exception(
                "Sync PDF compile failed for report_type=%s", report_type
            )
            return _error_response(
                f"Failed to generate PDF: {exc}",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        filename = generator.get_filename(report_type, params)
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'

        from Tracker.services.core.access_log import record_access
        from Tracker.throttling import get_client_ip

        record_access(
            obj=GeneratedReport,
            user=request.user,
            action_type='report_download',
            object_repr=f'Report download: {report_type}',
            remote_addr=get_client_ip(request),
            payload={
                'report_type': report_type,
                'filename': filename,
                'params': params,
                'bytes': len(pdf_bytes),
            },
        )

        return response

    # ---- Metadata --------------------------------------------------------

    @extend_schema(
        # The handler returns a list of dicts, so the array is declared
        # directly -- inline_serializer(many=True) would wrap it in this
        # viewset's pagination envelope, which it does not use.
        responses={200: {
            'type': 'array',
            'items': {
                'type': 'object',
                'required': ['name', 'title', 'template'],
                'properties': {
                    'name': {'type': 'string'},
                    'title': {'type': 'string'},
                    'template': {'type': 'string'},
                },
            },
        }},
    )
    @action(detail=False, methods=["get"], url_path="types")
    def types(self, request):
        """Return a list of registered report types."""
        return Response([
            {"name": a.name, "title": a.title, "template": a.template_path}
            for a in get_all_adapters()
        ])

    @extend_schema(
        # pagination_class=None on the action below, so many=True generates a
        # plain array rather than this viewset's pagination envelope -- which is
        # what the handler actually returns. Same pattern as
        # integrations.catalog.
        responses={200: GeneratedReportSerializer(many=True)}
    )
    @action(detail=False, methods=["get"], url_path="history", pagination_class=None)
    def history(self, request):
        """List the current user's generated reports."""
        # tenant-safe: scoped to request.user; users belong to one tenant
        queryset = GeneratedReport.objects.filter(
            generated_by=request.user
        ).select_related("document", "generated_by")

        report_type = request.query_params.get("report_type")
        if report_type:
            queryset = queryset.filter(report_type=report_type)

        status_filter = request.query_params.get("status")
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        from Tracker.viewsets.base import query_int
        limit = query_int(request, "limit", 50)
        queryset = queryset[:limit]

        serializer = GeneratedReportSerializer(
            queryset, many=True, context={"request": request}
        )
        return Response(serializer.data)
