"""GET /api/NeedsYou/ — what is waiting on the requesting user (services/core/attention).

The home page's "Needs you" card (?limit=8) and the Inbox (no limit) read this one list.
"""
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from Tracker.permissions import TenantAccessPermission


def _record_serializer(kind):
    """The serializer each Inbox kind's own endpoint uses, so its rows render as before."""
    from Tracker.serializers.core import ApprovalRequestSerializer
    from Tracker.serializers.qms import CapaTasksSerializer, QuarantineDispositionSerializer
    return {
        'capa_task': CapaTasksSerializer,
        'approval': ApprovalRequestSerializer,
        'disposition': QuarantineDispositionSerializer,
    }.get(kind)


def _prefetch_records(buckets) -> dict:
    """Load what each record's serializer reads, for all the listed records at once.
    Each item carried its full record at ~10 queries apiece, and every page's shell asks
    for this list (slow-page timing 2026-12-02). Returns extra serializer context."""
    from django.db.models import prefetch_related_objects
    from Tracker.models import CapaTasks
    from Tracker.services.core.documents import documents_attached_to_many
    from Tracker.viewsets.qms import DISPOSITION_PREFETCH, DISPOSITION_SELECT
    by_kind: dict[str, list] = {}
    for items in buckets.values():
        for item in items:
            if item.record is not None:
                by_kind.setdefault(item.kind, []).append(item.record)
    extra = {}
    if by_kind.get('disposition'):
        prefetch_related_objects(by_kind['disposition'], *DISPOSITION_SELECT, *DISPOSITION_PREFETCH)
        # Which of their parts need a destruction record, for all of them at once
        # (QuarantineDispositionSerializer.core_destroy_required).
        from Tracker.services.reman.core import parts_needing_destruction
        asked = {d.part_id for d in by_kind['disposition'] if d.part_id}
        extra.update(destroy_part_ids=parts_needing_destruction(asked), destroy_part_ids_for=asked)
    tasks = by_kind.get('capa_task')
    if not tasks:
        return extra
    prefetch_related_objects(tasks, 'assigned_to', 'completed_by', 'assignees__user')
    # CapaTasksSerializer reads a task's documents from this when it's there.
    return {**extra,
            'capa_task_documents': documents_attached_to_many(CapaTasks, [t.pk for t in tasks])}


class AttentionItemSerializer(serializers.Serializer):
    kind = serializers.CharField()
    object_id = serializers.CharField()
    title = serializers.CharField()
    detail = serializers.CharField(allow_blank=True)
    due = serializers.DateField(allow_null=True)
    link = serializers.CharField()
    record = serializers.SerializerMethodField()

    @extend_schema_field(serializers.JSONField(allow_null=True))
    def get_record(self, item):
        cls = _record_serializer(item.kind)
        if cls is None or item.record is None:
            return None
        return cls(item.record, context=self.context).data


class NeedsYouSerializer(serializers.Serializer):
    overdue = AttentionItemSerializer(many=True)
    due_today = AttentionItemSerializer(many=True)
    this_week = AttentionItemSerializer(many=True)
    upcoming = AttentionItemSerializer(many=True)
    total = serializers.IntegerField()


class NeedsYouView(APIView):
    """What is waiting on you, from every area: grouped overdue / due today / this week
    / upcoming. Assigned work is the assignee's; unassigned work is everyone's who holds
    the permission its area acts with."""
    permission_classes = [IsAuthenticated, TenantAccessPermission]

    @extend_schema(
        parameters=[OpenApiParameter("limit", int, description="Keep the first N, overdue first.")],
        responses={200: NeedsYouSerializer},
    )
    def get(self, request):
        from Tracker.services.core.attention import needs_you
        limit = request.query_params.get('limit')
        try:
            limit = int(limit) if limit not in (None, '') else None
        except ValueError:
            return Response({'detail': 'limit must be a whole number.'},
                            status=status.HTTP_400_BAD_REQUEST)
        result = needs_you(request.tenant, request.user, limit=limit)
        ctx = {'request': request, **_prefetch_records(result['buckets'])}
        data = {b: AttentionItemSerializer(items, many=True, context=ctx).data
                for b, items in result['buckets'].items()}
        data['total'] = result['total']
        return Response(data)
