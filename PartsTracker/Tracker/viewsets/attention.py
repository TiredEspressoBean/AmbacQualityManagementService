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
        ctx = {'request': request}
        data = {b: AttentionItemSerializer(items, many=True, context=ctx).data
                for b, items in result['buckets'].items()}
        data['total'] = result['total']
        return Response(data)
