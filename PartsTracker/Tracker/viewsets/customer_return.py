"""Customer returns (RMA). Logic lives in services/qms/customer_return.py."""
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from rest_framework import filters, mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter
from rest_framework.response import Response

from Tracker.models import NCR, CustomerReturn, Parts, Processes
from Tracker.serializers.customer_return import (
    CustomerReturnSerializer,
    ReceiveReturnRequestSerializer,
    ReturnUnrepairedRequestSerializer,
)
from Tracker.serializers.shipping import CustomerShipmentSerializer
from Tracker.viewsets.base import TenantScopedMixin


class CustomerReturnViewSet(TenantScopedMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                            viewsets.GenericViewSet):
    """A shipped unit the customer sent back. Received by `receive` (never plain CRUD);
    sent back unrepaired by `return_unrepaired` on QA's decision. Never deleted."""
    queryset = (CustomerReturn.unscoped
                .select_related('customer', 'original_part', 'original_shipment',
                                'returned_part__part_type', 'work_order', 'ncr', 'received_by'))

    def get_queryset(self):
        # Whether QA's Return to customer decision waits to be carried out — one EXISTS
        # per row instead of a query each (can_return_unrepaired).
        from django.db.models import Exists, OuterRef
        from Tracker.models import QuarantineDisposition
        decided = (QuarantineDisposition.unscoped  # tenant-safe: correlated to a scoped return
                   .filter(part_id=OuterRef('returned_part_id'), archived=False,
                           disposition_type='RETURN_TO_CUSTOMER')
                   .exclude(current_state='CLOSED'))
        return super().get_queryset().annotate(_return_decided=Exists(decided))
    serializer_class = CustomerReturnSerializer
    http_method_names = ['get', 'post', 'head', 'options']
    filter_backends = [DjangoFilterBackend, OrderingFilter, filters.SearchFilter]
    search_fields = ['return_number', 'customer_reference', 'customer__name',
                     'original_part__ERP_id', 'ncr__ncr_number']
    filterset_fields = ['customer', 'original_part', 'returned_part', 'ncr', 'status']
    ordering_fields = ['received_at', 'return_number']
    ordering = ['-received_at']

    action_permissions = {
        'receive': ['add_customerreturn'],
        'return_unrepaired': ['change_customerreturn'],
    }
    # Sending one back acts on an existing return → change_ alone, not POST→add.
    crud_exempt_actions = {'return_unrepaired'}

    @extend_schema(request=ReceiveReturnRequestSerializer, responses={201: CustomerReturnSerializer},
                   description="Receive a shipped unit back from its customer: a new row for the "
                               "unit on its own work order, held under an NCR. The shipped row "
                               "is left as it went.")
    @action(detail=False, methods=['post'], url_path='receive')
    def receive(self, request):
        from Tracker.services.qms.customer_return import receive_return
        req = ReceiveReturnRequestSerializer(data=request.data)
        req.is_valid(raise_exception=True)
        d = req.validated_data
        part = Parts.objects.filter(pk=d['part']).select_related('part_type').first()  # tenant-safe: .objects auto-scopes (request context)
        process = Processes.objects.filter(pk=d['process']).first()  # tenant-safe: .objects auto-scopes (request context)
        ncr = NCR.objects.filter(pk=d['ncr']).first() if d.get('ncr') else None  # tenant-safe: .objects auto-scopes (request context)
        if part is None:
            return Response({'detail': 'Part not found.'}, status=status.HTTP_400_BAD_REQUEST)
        if d.get('ncr') and ncr is None:
            return Response({'detail': 'NCR not found.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            customer_return = receive_return(
                part, user=request.user, process=process, complaint=d['complaint'],
                customer_reference=d['customer_reference'], ncr=ncr)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(CustomerReturnSerializer(customer_return).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=ReturnUnrepairedRequestSerializer,
                   responses={201: CustomerShipmentSerializer},
                   description="Ship the returned unit back as it came, on QA's Return to "
                               "customer unrepaired decision: no CoC, the unit ends Return "
                               "completed.")
    @action(detail=True, methods=['post'], url_path='return_unrepaired')
    def return_unrepaired(self, request, pk=None):
        from Tracker.services.qms.customer_return import return_unrepaired
        req = ReturnUnrepairedRequestSerializer(data=request.data)
        req.is_valid(raise_exception=True)
        try:
            shipment = return_unrepaired(self.get_object(), user=request.user, **req.validated_data)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(CustomerShipmentSerializer(shipment).data, status=status.HTTP_201_CREATED)
