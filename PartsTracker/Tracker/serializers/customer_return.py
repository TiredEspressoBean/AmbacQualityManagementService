"""Customer returns (RMA) — services/qms/customer_return.py holds the logic."""
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from Tracker.models import CustomerReturn


class CustomerReturnSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    original_erp_id = serializers.CharField(source='original_part.ERP_id', read_only=True)
    original_shipment_number = serializers.CharField(
        source='original_shipment.shipment_number', read_only=True, allow_null=True)
    returned_part_status = serializers.CharField(source='returned_part.part_status', read_only=True)
    part_type_name = serializers.CharField(source='returned_part.part_type.name', read_only=True,
                                           allow_null=True)
    work_order_erp_id = serializers.CharField(source='work_order.ERP_id', read_only=True)
    ncr_number = serializers.CharField(source='ncr.ncr_number', read_only=True)
    received_by_name = serializers.SerializerMethodField()
    outcome = serializers.SerializerMethodField()
    outcome_label = serializers.SerializerMethodField()
    is_open = serializers.SerializerMethodField()
    can_return_unrepaired = serializers.SerializerMethodField()

    class Meta:
        model = CustomerReturn
        fields = [
            'id', 'return_number', 'customer', 'customer_name', 'customer_reference', 'complaint',
            'original_part', 'original_erp_id', 'original_shipment', 'original_shipment_number',
            'returned_part', 'returned_part_status', 'part_type_name',
            'work_order', 'work_order_erp_id', 'ncr', 'ncr_number',
            'received_at', 'received_by', 'received_by_name',
            'status', 'outcome', 'outcome_label', 'closed_at', 'is_open', 'can_return_unrepaired',
        ]
        read_only_fields = fields
        extra_kwargs = {'closed_at': {'allow_null': True}}

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_received_by_name(self, obj):
        u = obj.received_by
        return (u.get_full_name() or u.username) if u is not None else None

    @extend_schema_field(serializers.ChoiceField(
        choices=['SHIPPED_AGAIN', 'SCRAPPED', 'RETURNED_UNREPAIRED', 'TO_STOCK', 'CANCELLED'],
        allow_null=True))
    def get_outcome(self, obj):
        return obj.outcome or None   # stored, set once by the ending event

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_outcome_label(self, obj):
        return obj.get_outcome_display() if obj.outcome else None

    @extend_schema_field(serializers.BooleanField())
    def get_is_open(self, obj):
        return obj.status == 'OPEN'

    @extend_schema_field(serializers.BooleanField())
    def get_can_return_unrepaired(self, obj):
        """QA has decided Return to customer unrepaired (still to carry out), and the
        return is open. Annotated on the list (CustomerReturnViewSet); one query otherwise."""
        if obj.status != 'OPEN':
            return False
        decided = getattr(obj, '_return_decided', None)
        if decided is None:
            from Tracker.services.qms.customer_return import _decided_to_return
            d = _decided_to_return(obj)
            decided = d is not None and d.current_state != 'CLOSED'
        return bool(decided)


class ReceiveReturnRequestSerializer(serializers.Serializer):
    part = serializers.UUIDField(help_text="The shipped unit coming back.")
    process = serializers.UUIDField(help_text="The process its return work order runs.")
    complaint = serializers.CharField(help_text="What the customer says is wrong.")
    customer_reference = serializers.CharField(required=False, allow_blank=True, default='')
    ncr = serializers.UUIDField(required=False, allow_null=True, default=None,
                                help_text="An open NCR to put it on; else a new one is raised.")


class ReturnUnrepairedRequestSerializer(serializers.Serializer):
    carrier = serializers.CharField(required=False, allow_blank=True, default='')
    tracking_number = serializers.CharField(required=False, allow_blank=True, default='')
    reference = serializers.CharField(required=False, allow_blank=True, default='')
    notes = serializers.CharField(required=False, allow_blank=True, default='')
