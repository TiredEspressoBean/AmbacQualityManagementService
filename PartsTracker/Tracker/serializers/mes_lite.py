# serializers/mes_lite.py - Manufacturing, Orders, Parts & Processes
from django.db import models
from drf_spectacular.utils import extend_schema_field, inline_serializer
from rest_framework import serializers
from Tracker.models import part_status_meaning as status_meaning
from Tracker.serializers.fields import TenantScopedPrimaryKeyRelatedField

from Tracker.models.scheduling import Fixture, StepTiming
from Tracker.models.mes_lite import PROGRESS_DONE_STATUSES
from Tracker.models import (
    # MES Lite models
    Orders, OrdersStatus, OrderLine, OrderLineStatus, Parts, PartsStatus,
    WorkOrder, WorkOrderStatus,
    Steps, PartTypes, Processes, StepExecution, ProcessStep, StepEdge, EdgeType,
    OutsideProcessShipment, StepGateKind,
    # MES Standard models
    EquipmentType, Equipments, TimeEntry, MaterialUsage, Shift,
    # QMS models
    QualityReports, MeasurementResult, QuarantineDisposition,
    # Core models
    ExternalAPIOrderIdentifier, User, Companies, Documents,
    # Milestone models
    Milestone, MilestoneTemplate,
)

from .core import SecureModelMixin, BulkOperationsMixin, UserSelectSerializer, CompanySerializer


# ===== METHOD-FIELD SHAPES =====
#
# gate_info and latest_note are dicts built in Orders (models/mes_lite.py), so
# only extend_schema_field can describe them. They were both declared as a bare
# DictField, which generates an empty object -- enough to pass --fail-on-warn,
# but the frontend then can't read a single key without casting, and three
# `as any` suppressions grew up around exactly that.
#
# "required" is not decoration here: without it every key generates optional and
# the consumer is back to undefined-checking fields the server always sends.

_GATE_SCHEMA = {
    "type": "object",
    "required": ["name", "full_name", "is_current", "is_completed"],
    "properties": {
        "name": {"type": "string"},
        "full_name": {"type": "string"},
        "is_current": {"type": "boolean"},
        "is_completed": {"type": "boolean"},
    },
}

_GATE_INFO_SCHEMA = {
    "type": "object",
    "nullable": True,
    "required": ["current_gate_name", "current_gate_full_name", "is_in_progress", "gates"],
    "properties": {
        "current_gate_name": {"type": "string"},
        "current_gate_full_name": {"type": "string"},
        "is_in_progress": {"type": "boolean"},
        # Position/progress are only emitted while the milestone is in progress.
        "current_position": {"type": "integer"},
        "total_gates": {"type": "integer"},
        "progress_percent": {"type": "number"},
        "gates": {"type": "array", "items": _GATE_SCHEMA},
    },
}

# The `*_info` method fields below were all bare DictField, which generates an
# empty object -- so no consumer could read a key without casting. Types here
# are taken from the model fields the methods actually read (PartTypes.version
# is a PositiveIntegerField, ID_prefix and Steps.description are nullable, and
# so on); getting one wrong would make the zod client reject the response.

_PART_TYPE_INFO_SCHEMA = {
    "type": "object",
    "nullable": True,
    "required": ["id", "name", "version", "ID_prefix"],
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "name": {"type": "string"},
        "version": {"type": "integer"},
        "ID_prefix": {"type": "string", "nullable": True},
    },
}

_STEP_INFO_SCHEMA = {
    "type": "object",
    "nullable": True,
    "required": ["id", "name", "order", "description", "is_last_step", "process_name"],
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "name": {"type": "string"},
        # order and process_name are null when the part has no work order, so
        # there is no process to resolve the step's position within.
        "order": {"type": "integer", "nullable": True},
        "description": {"type": "string", "nullable": True},
        "is_last_step": {"type": "boolean"},
        "process_name": {"type": "string", "nullable": True},
    },
}

_PROCESS_INFO_SCHEMA = {
    "type": "object",
    "nullable": True,
    "required": ["id", "name", "version"],
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "name": {"type": "string"},
        "version": {"type": "integer"},
    },
}

# One entry from the customer_note timeline. timestamp is null for notes in the
# pre-timeline format, which get_notes still parses.
# The aggregate read-only fields below were `DictField()` / `ListField()` with
# no inner shape, which generates `{}` / `unknown[]` in the client -- so a
# consumer could read any property off them and get undefined rather than a
# compile error. OrderDetailsPage cast the whole response to `any` to cope,
# which then opted every field on it out of checking.

_STAGE_SCHEMA = {
    "type": "object",
    "required": ["name", "is_completed", "is_current", "step_id", "order"],
    "properties": {
        "name": {"type": "string"},
        "is_completed": {"type": "boolean"},
        "is_current": {"type": "boolean"},
        "step_id": {"type": "string", "format": "uuid"},
        "order": {"type": "integer"},
        # Added by get_detailed_stage_info on top of get_process_stages.
        "sampling_info": {
            "type": "object",
            "properties": {
                "total_parts": {"type": "integer"},
                "sampled_parts": {"type": "integer"},
                "sampling_rate": {"type": "number"},
            },
        },
    },
}

_PARTS_SUMMARY_SCHEMA = {
    "type": "object",
    "nullable": True,
    "required": ["total_parts", "completed_parts"],
    "properties": {
        "total_parts": {"type": "integer"},
        "completed_parts": {"type": "integer"},
        # A LIST of {id, name, count}, one per step — see `Orders.get_step_distribution`.
        # This was declared as an object ("step_id -> count, keys are dynamic"), which
        # described an older implementation. The method returns a list and has for some
        # time, so the generated zod client rejected EVERY /api/Orders/ response and the
        # Orders editor rendered an empty table with the reason only in the console.
        # Invisible to backend tests (they read Python, not the contract) and to tsc
        # (it checks code against types, not responses against the schema).
        "step_distribution": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    # Nullable: `Parts.step` is nullable, so a part sitting at no step
                    # groups under a null step_id. One order in the demo data has one.
                    "id": {"type": "string", "nullable": True},
                    "name": {"type": "string"},
                    "count": {"type": "integer"},
                },
            },
        },
    },
}

_CUSTOMER_PARTS_SUMMARY_SCHEMA = {
    "type": "object",
    "nullable": True,
    "required": ["total_parts", "completed_parts", "progress_percent"],
    "properties": {
        "total_parts": {"type": "integer"},
        "completed_parts": {"type": "integer"},
        "progress_percent": {"type": "number"},
    },
}

# One note. Not nullable: an entry in a timeline is always a note.
_NOTE_ITEM_SCHEMA = {
    "type": "object",
    "required": ["timestamp", "user", "visibility", "message"],
    "properties": {
        "timestamp": {"type": "string", "nullable": True},
        "user": {"type": "string"},
        "visibility": {"type": "string"},
        "message": {"type": "string"},
    },
}

# `latest_note` is the nullable one -- an order may have no notes yet. Keeping
# the nullability on the FIELD rather than on the item schema matters: reused
# as an array item it made every timeline entry `Note | null`, forcing callers
# to null-check rows that cannot be null.
_NOTE_SCHEMA = {**_NOTE_ITEM_SCHEMA, "nullable": True}


# ===== STAGE SERIALIZERS =====

class StageSerializer(serializers.Serializer):
    """Serializer for process stages"""
    name = serializers.CharField()
    timestamp = serializers.DateTimeField(allow_null=True)
    is_completed = serializers.BooleanField()
    is_current = serializers.BooleanField()


# ===== ORDERS SERIALIZERS =====

class OrderLineSerializer(SecureModelMixin):
    """One demand line on an order.

    `remaining_quantity` is derived rather than stored: it is `quantity` minus the
    quantity on non-cancelled work orders pegged to the line. Storing it would mean
    keeping a counter correct across work-order create, cancel, split and quantity
    change — five places that would each have to remember, and one that forgets leaves
    demand that either double-plans or silently disappears.
    """

    part_type_name = serializers.SerializerMethodField()
    planned_quantity = serializers.SerializerMethodField()
    remaining_quantity = serializers.SerializerMethodField()
    short_closed_shortfall = serializers.SerializerMethodField()
    fulfilment_warning = serializers.SerializerMethodField()

    class Meta:
        model = OrderLine
        fields = (
            'id', 'order', 'line_number', 'part_type', 'part_type_name',
            'quantity', 'planned_quantity', 'remaining_quantity', 'short_closed_shortfall',
            'due_date', 'fulfilment', 'fulfilment_warning',
            'status', 'notes', 'created_at', 'updated_at', 'archived',
        )
        read_only_fields = ('created_at', 'updated_at', 'part_type_name',
                            'planned_quantity', 'remaining_quantity', 'short_closed_shortfall',
                            'fulfilment_warning')

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_fulfilment_warning(self, obj):
        """Received cores disagreeing with the line's fulfilment. A consistency check only —
        the line's own setting is the rule (2026-11-03)."""
        from Tracker.services.mes.order_line import fulfilment_warning
        return fulfilment_warning(obj)

    @extend_schema_field(serializers.IntegerField())
    def get_short_closed_shortfall(self, obj):
        from Tracker.services.mes.order_line import short_closed_shortfall
        return short_closed_shortfall(obj)

    @extend_schema_field(serializers.CharField())
    def get_part_type_name(self, obj):
        return obj.part_type.name if obj.part_type_id else ''

    @extend_schema_field(serializers.IntegerField())
    def get_planned_quantity(self, obj):
        return obj.planned_quantity

    @extend_schema_field(serializers.IntegerField())
    def get_remaining_quantity(self, obj):
        return obj.remaining_quantity


class OrdersSerializer(SecureModelMixin, BulkOperationsMixin):
    """Enhanced orders serializer with user filtering and features"""
    order_status = serializers.ChoiceField(choices=OrdersStatus.choices)

    # Display fields
    customer_info = serializers.SerializerMethodField()
    company_info = serializers.SerializerMethodField()
    parts_summary = serializers.SerializerMethodField()
    process_stages = serializers.SerializerMethodField()
    gate_info = serializers.SerializerMethodField()
    latest_note = serializers.SerializerMethodField()
    notes_timeline = serializers.SerializerMethodField()

    # Legacy fields for compatibility - using SerializerMethodField to handle null relations safely
    customer_first_name = serializers.SerializerMethodField()
    customer_last_name = serializers.SerializerMethodField()
    company_name = serializers.SerializerMethodField()

    # Write fields
    customer = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), allow_null=True, required=False)
    company = TenantScopedPrimaryKeyRelatedField(queryset=Companies.unscoped.all(), allow_null=True, required=False)
    # TODO: Remove current_hubspot_gate after Phase 5 cleanup (replaced by current_milestone)
    current_hubspot_gate = TenantScopedPrimaryKeyRelatedField(queryset=ExternalAPIOrderIdentifier.unscoped.all(),
                                                              allow_null=True, required=False)
    current_milestone = TenantScopedPrimaryKeyRelatedField(
        queryset=Milestone.unscoped.all(), allow_null=True, required=False
    )

    class Meta:
        model = Orders
        fields = (
        'id', 'order_number', 'name', 'customer_note', 'latest_note', 'notes_timeline', 'customer', 'customer_info', 'company', 'company_info',
        'estimated_completion', 'original_completion_date', 'order_status',
        'current_hubspot_gate',  # TODO: Remove after Phase 5 cleanup
        'current_milestone', 'parts_summary',
        'process_stages', 'gate_info', 'customer_first_name', 'customer_last_name', 'company_name',
        # Contract destruction: units not returned to the customer are destroyed (34b).
        'destroy_unreturned_units',
        'created_at', 'updated_at', 'archived')
        read_only_fields = (
            'order_number', 'created_at', 'updated_at', 'parts_summary', 'process_stages', 'gate_info', 'customer_info', 'company_info',
            'customer_first_name', 'customer_last_name', 'company_name', 'original_completion_date', 'latest_note', 'notes_timeline')

    def update(self, instance, validated_data):
        previous = instance.estimated_completion
        old_status = instance.order_status
        instance = super().update(instance, validated_data)
        from Tracker.services.mes.orders import note_completion_change
        note_completion_change(instance, previous)
        # Set Completed by hand (a short accepted): it sticks against every automatic
        # recheck until new demand reopens it (work_order.recheck_order). Set to anything
        # else by hand, that mark goes.
        if instance.order_status != old_status:
            by_hand = instance.order_status == OrdersStatus.COMPLETED
            if instance.completed_by_hand != by_hand:
                instance.completed_by_hand = by_hand
                instance.save(update_fields=['completed_by_hand'])
        return instance

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_customer_info(self, obj):
        if obj.customer:
            return UserSelectSerializer(obj.customer).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_company_info(self, obj):
        if obj.company:
            return CompanySerializer(obj.company, context=self.context).data
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_first_name(self, obj):
        """Safe access to customer first name"""
        return obj.customer.first_name if obj.customer else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_last_name(self, obj):
        """Safe access to customer last name"""
        return obj.customer.last_name if obj.customer else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_company_name(self, obj):
        """Safe access to company name"""
        return obj.company.name if obj.company else None

    @extend_schema_field(_PARTS_SUMMARY_SCHEMA)
    def get_parts_summary(self, obj):
        """Use model method for parts distribution"""
        return {'total_parts': obj.parts.count(), 'step_distribution': obj.get_step_distribution(),
                'completed_parts': obj.parts.filter(part_status__in=PROGRESS_DONE_STATUSES).count()}

    @extend_schema_field({"type": "array", "items": _STAGE_SCHEMA})
    def get_process_stages(self, obj):
        """Use enhanced model method for detailed stage info"""
        return obj.get_detailed_stage_info()

    @extend_schema_field(_GATE_INFO_SCHEMA)
    def get_gate_info(self, obj):
        """Get milestone/gate progress information. Reads from current_milestone, falls back to legacy HubSpot."""
        return obj.get_gate_info()

    @extend_schema_field(_NOTE_SCHEMA)
    def get_latest_note(self, obj):
        """Get the most recent note"""
        return obj.get_latest_note()

    @extend_schema_field({"type": "array", "items": _NOTE_ITEM_SCHEMA})
    def get_notes_timeline(self, obj):
        """Get all notes (staff sees all, including internal)"""
        return obj.get_notes(customer_view=False)


class TrackerPageOrderSerializer(SecureModelMixin):
    """Legacy tracker page order serializer"""
    order_status = serializers.ChoiceField(choices=OrdersStatus.choices)
    stages = serializers.SerializerMethodField()
    customer = serializers.SerializerMethodField()
    company = CompanySerializer(read_only=True, allow_null=True)

    class Meta:
        model = Orders
        # TODO: Remove hubspot fields from exclude after Phase 5 cleanup (fields will be dropped from model)
        exclude = ['hubspot_deal_id', 'last_synced_hubspot_stage', 'current_hubspot_gate']

    @extend_schema_field(serializers.ListField())
    def get_stages(self, order):
        """Use the model method for process stages"""
        return order.get_process_stages()

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_customer(self, obj):
        """Get customer info"""
        if obj.customer:
            return UserSelectSerializer(obj.customer).data
        return None


class TrackerShipmentSerializer(serializers.Serializer):
    """What shipped against an order, as a customer may see it: the shipment and the
    serials in it — no internal detail."""
    id = serializers.UUIDField()
    shipment_number = serializers.CharField()
    shipped_at = serializers.DateTimeField(allow_null=True)
    expected_delivery = serializers.DateField(allow_null=True)
    carrier = serializers.CharField(allow_blank=True)
    tracking_number = serializers.CharField(allow_blank=True)
    serials = serializers.ListField(child=serializers.CharField())
    # Whether a CoC is offered: the CoC's own rule (shipment_documents.certifiable_items).
    certifiable = serializers.BooleanField()


class CustomerOrderSerializer(serializers.ModelSerializer):
    """
    Read-only serializer for customer-facing order tracking.

    Exposes only what customers need to see:
    - Order identification and status
    - Delivery dates (original and estimated)
    - Progress tracking (stages, gates)
    - Customer notes

    Excludes internal fields like FK IDs, HubSpot internals, archived status.
    """
    order_status = serializers.CharField(source='get_order_status_display', read_only=True)
    order_status_code = serializers.CharField(source='order_status', read_only=True)

    # Progress info
    process_stages = serializers.SerializerMethodField()
    gate_info = serializers.SerializerMethodField()
    parts_summary = serializers.SerializerMethodField()
    # Traceability a customer can see (2026-10-08): what shipped, when, which serials.
    shipments = serializers.SerializerMethodField()

    # Notes (filtered to visible only)
    latest_note = serializers.SerializerMethodField()
    notes_timeline = serializers.SerializerMethodField()

    # Company display name (not the FK)
    company_name = serializers.SerializerMethodField()

    # Customer name fields
    customer_first_name = serializers.CharField(source='customer.first_name', read_only=True, allow_null=True)
    customer_last_name = serializers.CharField(source='customer.last_name', read_only=True, allow_null=True)

    # Who else was given access, for the order page's People card. Names only — a
    # customer sees this card too, so no emails.
    viewers = serializers.SerializerMethodField()

    @extend_schema_field(serializers.ListField(child=inline_serializer(
        name='OrderViewerInfo', fields={
            'name': serializers.CharField(),
            'invitation_type': serializers.CharField(),
        })))
    def get_viewers(self, obj):
        # Prefetched by TrackerOrderViewSet (orderviewer_set__user), so a list page
        # doesn't run one query per order.
        rows = sorted(obj.orderviewer_set.all(), key=lambda r: r.invited_at)
        return [{'name': r.user.display_name, 'invitation_type': r.get_invitation_type_display()}
                for r in rows if not r.is_expired]

    class Meta:
        model = Orders
        fields = (
            'id',
            'order_number',
            'name',
            'viewers',
            'latest_note',
            'notes_timeline',
            'order_status',
            'order_status_code',
            'estimated_completion',
            'original_completion_date',
            'process_stages',
            'gate_info',
            'parts_summary',
            'shipments',
            'company_name',
            'customer_first_name',
            'customer_last_name',
            'created_at',
            'updated_at',
        )
        read_only_fields = fields  # All fields are read-only

    @extend_schema_field(TrackerShipmentSerializer(many=True))
    def get_shipments(self, obj):
        """The order's shipments, newest first, each with its serials. Voided ones
        (a recording mistake) are left out."""
        from Tracker.models import Parts
        by_shipment: dict = {}
        for part in (Parts.objects  # tenant-safe: auto-scoped; the order is the caller's
                     .filter(order=obj, customer_shipment__isnull=False,
                             customer_shipment__is_voided=False)
                     .select_related('customer_shipment')
                     .order_by('ERP_id')):
            s = part.customer_shipment
            entry = by_shipment.setdefault(s.pk, {
                'id': s.pk, 'shipment_number': s.shipment_number, 'shipped_at': s.shipped_at,
                'expected_delivery': s.expected_delivery, 'carrier': s.carrier or '',
                'tracking_number': s.tracking_number or '', 'serials': [],
            })
            entry['serials'].append(part.ERP_id)
            entry.setdefault('_shipment', s)
        from Tracker.reports.adapters.shipment_documents import certifiable_items
        for entry in by_shipment.values():
            entry['certifiable'] = certifiable_items(entry.pop('_shipment')) > 0
        # Newest first; an undated shipment sorts last.
        rows = sorted(by_shipment.values(),
                      key=lambda e: (e['shipped_at'] is not None, e['shipped_at'] or 0), reverse=True)
        return TrackerShipmentSerializer(rows, many=True).data

    @extend_schema_field({"type": "array", "items": _STAGE_SCHEMA})
    def get_process_stages(self, obj):
        """Get detailed stage info for progress tracking"""
        return obj.get_detailed_stage_info()

    @extend_schema_field(_GATE_INFO_SCHEMA)
    def get_gate_info(self, obj):
        """Get milestone/gate progress information. Reads from current_milestone, falls back to legacy HubSpot."""
        return obj.get_gate_info()

    @extend_schema_field(_CUSTOMER_PARTS_SUMMARY_SCHEMA)
    def get_parts_summary(self, obj):
        """Summary of parts progress using weighted position through workflow."""
        from Tracker.models import ProcessStep

        total = obj.parts.count()
        completed = obj.parts.filter(part_status__in=PROGRESS_DONE_STATUSES).count()

        if total == 0:
            return {
                'total_parts': 0,
                'completed_parts': 0,
                'progress_percent': 0.0
            }

        # Get the process from work order
        wo = obj.related_orders.filter(process__isnull=False).first()
        if not wo or not wo.process:
            # Fall back to simple completed count
            return {
                'total_parts': total,
                'completed_parts': completed,
                'progress_percent': round((completed / total * 100), 1)
            }

        # Build step order map
        process_steps = ProcessStep.objects.filter(process=wo.process).order_by('order')
        step_order_map = {ps.step_id: ps.order for ps in process_steps}
        total_steps = process_steps.count()

        if total_steps == 0:
            return {
                'total_parts': total,
                'completed_parts': completed,
                'progress_percent': 0.0
            }

        # Calculate weighted progress based on part positions
        # Step order is 1-based, so step_order / total_steps gives progress
        total_progress = 0.0
        for part in obj.parts.select_related('step').all():
            if part.part_status in PROGRESS_DONE_STATUSES:
                # Completed parts (and harvested cores) count as 100%
                total_progress += 1.0
            elif part.step_id and part.step_id in step_order_map:
                # Progress = step_order / total_steps (1-based order)
                # Step 1 of 11 = 9%, Step 4 of 11 = 36%, Step 11 of 11 = 100%
                step_order = step_order_map[part.step_id]
                total_progress += step_order / total_steps
            # Parts with no step or not in process count as 0%

        progress_percent = round((total_progress / total) * 100, 1)

        return {
            'total_parts': total,
            'completed_parts': completed,
            'progress_percent': progress_percent
        }

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_company_name(self, obj):
        """Safe access to company name"""
        return obj.company.name if obj.company else None

    @extend_schema_field(_NOTE_SCHEMA)
    def get_latest_note(self, obj):
        """Get the most recent visible note"""
        return obj.get_latest_note(customer_view=True)

    @extend_schema_field({"type": "array", "items": _NOTE_ITEM_SCHEMA})
    def get_notes_timeline(self, obj):
        """Get all visible notes (internal notes filtered out)"""
        return obj.get_notes(customer_view=True)


# ===== PARTS SERIALIZERS =====

class WorkOrderCoreSerializer(serializers.Serializer):
    """A core on a teardown work order, for the control surface.

    A teardown WO's subjects are cores, not parts, so a control page that only renders
    parts shows an empty job. This is the minimum a planner needs to work one: where
    each core is, what came out of it, and which way it leaves.
    """
    id = serializers.UUIDField(read_only=True)
    core_number = serializers.CharField(read_only=True)
    serial_number = serializers.CharField(read_only=True, allow_blank=True)
    status = serializers.CharField(read_only=True)
    condition_grade = serializers.CharField(read_only=True, allow_blank=True)
    customer = serializers.UUIDField(source='customer_id', read_only=True, allow_null=True)
    customer_name = serializers.CharField(source='customer.name', read_only=True, allow_null=True)
    fulfilment_mode = serializers.CharField(read_only=True)
    returns_to_customer = serializers.BooleanField(read_only=True)
    harvested_component_count = serializers.IntegerField(read_only=True)
    usable_component_count = serializers.IntegerField(read_only=True)
    step_name = serializers.CharField(source='step.name', read_only=True, allow_null=True)
    # The part this core IS — what the operator runtime opens to work the unit.
    part = serializers.UUIDField(source='part_id', read_only=True)


class PartsSerializer(SecureModelMixin, BulkOperationsMixin):
    """Enhanced parts serializer using model methods"""

    # A core is a part; this is the role row when it plays one. Nullable on purpose —
    # almost every part is not a core.
    core_role = serializers.SerializerMethodField()
    # A core whose order requires units not returned to be destroyed: scrapping it takes
    # the destruction record (user ruling 2026-12-15). False for any other part.
    core_destroy_required = serializers.SerializerMethodField()

    # Who is working the part now (open execution's operator); null when nobody.
    current_operator_name = serializers.SerializerMethodField()

    # QA status from model properties (single source of truth)
    needs_qa = serializers.BooleanField(read_only=True)
    qa_completed = serializers.BooleanField(read_only=True)

    # Display fields using model methods
    quality_info = serializers.SerializerMethodField()

    # Related object info
    part_type_info = serializers.SerializerMethodField()
    step_info = serializers.SerializerMethodField()

    # Legacy compatibility fields
    has_error = serializers.SerializerMethodField(read_only=True)
    part_type_name = serializers.SerializerMethodField(read_only=True)
    process = serializers.SerializerMethodField(read_only=True)
    process_name = serializers.SerializerMethodField(read_only=True)
    order_name = serializers.SerializerMethodField()
    step_name = serializers.SerializerMethodField(read_only=True)
    step_description = serializers.SerializerMethodField(read_only=True)
    work_order_erp_id = serializers.SerializerMethodField()
    # Blank charfield-with-choices serializes as "" — but the generated FE zod enum only
    # allows the choice values, so "" is rejected at runtime. Emit null when unset instead.
    lot_split_reason = serializers.SerializerMethodField()
    reserved_for_core_number = serializers.CharField(
        source='reserved_for_core.core_number', read_only=True, allow_null=True)
    # The shipment it left on (its SHP number), for the part page; null until it ships.
    customer_shipment_number = serializers.CharField(
        source='customer_shipment.shipment_number', read_only=True, allow_null=True)

    # Write fields
    step = TenantScopedPrimaryKeyRelatedField(queryset=Steps.unscoped.all(), required=False, allow_null=True)
    part_type = TenantScopedPrimaryKeyRelatedField(queryset=PartTypes.unscoped.all())
    order = TenantScopedPrimaryKeyRelatedField(queryset=Orders.unscoped.all(), required=False, allow_null=True)
    work_order = TenantScopedPrimaryKeyRelatedField(queryset=WorkOrder.unscoped.all(), required=False, allow_null=True)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_current_operator_name(self, obj):
        if hasattr(obj, '_operator_username'):
            full = f"{obj._operator_first or ''} {obj._operator_last or ''}".strip()
            return full or obj._operator_username or None
        ex = (StepExecution.objects.open()  # tenant-safe: FK-correlated to a scoped part
              .filter(part=obj, assigned_to__isnull=False)
              .select_related('assigned_to').order_by('-visit_number').first())
        if ex is None:
            return None
        return ex.assigned_to.get_full_name() or ex.assigned_to.username

    awaiting_recapture = serializers.SerializerMethodField()

    @extend_schema_field(serializers.BooleanField())
    def get_awaiting_recapture(self, obj) -> bool:
        """Held, but a result at its step was voided and not yet taken again: it may be
        started for that re-capture only, so the new result is on record before QA
        closes the disposition (user decision 2026-10-22: re-inspect first, then close)."""
        from Tracker.services.qms.report_supersede import awaiting_recapture
        return awaiting_recapture(obj)

    class Meta:
        model = Parts
        fields = ('id', 'ERP_id', 'part_status', 'requires_sampling', 'needs_qa', 'qa_completed',
                  'current_operator_name', 'awaiting_recapture',
                  'order', 'part_type', 'part_type_info', 'step', 'step_info', 'work_order', 'quality_info',
                  'created_at', 'updated_at', 'has_error', 'part_type_name', 'process_name', 'order_name',
                  'step_name', 'step_description', 'work_order_erp_id', 'sampling_rule',
                  'sampling_ruleset', 'sampling_context', 'process', 'total_rework_count', 'archived',
                  # Reservation: non-null means the part belongs to a specific core's
                  # customer rather than to stock. Read-only here — it is written at
                  # accept time and released through its own service, never as a side
                  # effect of editing a part.
                  'reserved_for_core', 'reserved_for_core_number',
                  # The reman core this part IS, when it plays that role — null for an
                  # ordinary part. What the DWI runtime reads to reach the unit's rebuild
                  # plan (Documents/CORE_AS_PART_DESIGN.md).
                  'core_role', 'core_destroy_required',
                  # Lot-split genealogy (PART grain — distinct from WorkOrder.split_reason/at).
                  'split_from_lot', 'lot_split_reason', 'lot_split_at', 'rejoined_at',
                  # Where the unit sits. Changed only by a recorded move (Parts/move).
                  'location', 'storage_location',
                  'customer_shipment', 'customer_shipment_number')
        read_only_fields = (
            'created_at', 'updated_at', 'requires_sampling', 'needs_qa', 'qa_completed', 'quality_info',
            'part_type_info', 'step_info', 'has_error', 'part_type_name', 'process_name', 'order_name',
            'step_name', 'step_description', 'work_order_erp_id', 'process', 'awaiting_recapture',
            'total_rework_count', 'step',  # Step changes must go through increment action for validation
            # Set by events and by the dedicated actions (Parts/scrap, hold, release,
            # correct_status), each recording why; a free edit let anyone take a unit
            # past quarantine, gates and shipping (user ruling 2026-11-30). New parts start
            # PENDING.
            'part_status',
            # Lot-split state is driven by split_from_lot / rejoin_to_lot services, not direct writes.
            # (lot_split_reason is a SerializerMethodField below, inherently read-only.)
            'split_from_lot', 'lot_split_at', 'rejoined_at',
            'reserved_for_core', 'reserved_for_core_number', 'location', 'storage_location',
            # Set by Ship / void (services/mes/shipping), never by an edit.
            'customer_shipment', 'customer_shipment_number')

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # A part harvested from a repair-and-return core is the customer's property.
        # This is the boundary where one could be attached to somebody else's job:
        # parts are otherwise created fresh per work order, never drawn from stock.
        if 'work_order' in attrs and self.instance is not None:
            from Tracker.services.reman.reservation import assert_work_order_allowed
            assert_work_order_allowed(self.instance, attrs['work_order'])
        if self.instance is not None and 'work_order' in attrs:
            self._validate_core_part(attrs)
        # Into rework only through Send to rework, which asks why and opens the NCR QA
        # sees — a bare step move put a part on a rework step with no record at all
        # (user decision 2026-10-21).
        new_step = attrs.get('step')
        if (self.instance is not None and new_step is not None
                and new_step.pk != self.instance.step_id and new_step.step_type == 'REWORK'):
            raise serializers.ValidationError({'step': [
                "Send it to rework instead — that records why and opens the disposition "
                "QA reviews."]})
        return attrs

    def _validate_core_part(self, attrs):
        """A core's part follows its reman stage (Documents/CORE_AS_PART_DESIGN.md), so
        an edit here must not move it around the stage: its order is set by teardown
        planning and its ending by the core's own actions."""
        from Tracker.services.reman.core_part import assert_status_settable
        from Tracker.services.reman.core_steps import core_of

        part = self.instance
        core = core_of(part)
        if core is None:
            return
        if 'work_order' in attrs and attrs['work_order'] != part.work_order:
            raise serializers.ValidationError({'work_order': (
                f"{core.core_number} is a core; it is put on a work order by planning its "
                "teardown, not by editing the part")})
        new_status = attrs.get('part_status', part.part_status)
        if new_status == part.part_status:
            return
        if new_status == PartsStatus.SCRAPPED:
            raise serializers.ValidationError({'part_status': (
                f"{core.core_number} is a core; scrap it from the core so its stage "
                "records it")})
        try:
            assert_status_settable(part, new_status)
        except ValueError as exc:
            raise serializers.ValidationError({'part_status': str(exc)}) from exc

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_lot_split_reason(self, obj):
        """Blank → null: a blank charfield-with-choices otherwise serializes as "",
        which the generated FE zod enum rejects at runtime."""
        return obj.lot_split_reason or None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_quality_info(self, obj):
        """The part's quality status, off its reports read once (PartsViewSet prefetches
        them). Same answers as has_quality_errors / get_latest_quality_status."""
        reports = list(obj.error_reports.all())
        latest = max(reports, key=lambda r: r.created_at, default=None)
        return {'has_errors': self._has_standing_fail(reports),
                'latest_status': latest.status if latest else None,
                'error_count': len(reports)}

    @staticmethod
    def _has_standing_fail(reports):
        # A superseded FAIL was withdrawn (its capture voided); it isn't a standing error.
        return any(r.status == 'FAIL' and r.superseded_at is None for r in reports)

    @extend_schema_field(_PART_TYPE_INFO_SCHEMA)
    def get_part_type_info(self, obj):
        if obj.part_type:
            return {'id': obj.part_type.id, 'name': obj.part_type.name, 'version': obj.part_type.version,
                    'ID_prefix': obj.part_type.ID_prefix}
        return None

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_core_role(self, obj):
        from Tracker.models import Core
        try:
            return obj.core_role.id
        except Core.DoesNotExist:
            return None

    @extend_schema_field(serializers.BooleanField())
    def get_core_destroy_required(self, obj):
        # Off the core role get_core_role already reads: an ordinary part — nearly all —
        # costs nothing more; only a core reads its order. Parts render as many small
        # nested lists (a disposition's affected parts), so a per-list query still grew
        # the disposition list (sweep 2026-12-15).
        from Tracker.models import Core
        from Tracker.services.reman.core import must_destroy
        try:
            core = obj.core_role
        except Core.DoesNotExist:
            return False
        return must_destroy(core)

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_process(self, obj):
        # Prefer work_order's locked process
        if obj.work_order and obj.work_order.process:
            return obj.work_order.process.id
        # Fallback: find approved process for part_type
        if obj.part_type:
            # The version in force: approved (else deprecated), not archived — approving
            # a revision archives its predecessor. After a part type edit the processes
            # follow it to the new version (services.core.version_links).
            process = (obj.part_type.processes
                       .filter(archived=False, status__in=['APPROVED', 'DEPRECATED'])
                       .order_by('status').first())  # 'APPROVED' sorts before 'DEPRECATED'
            if process:
                return process.id
        return None

    @extend_schema_field(_STEP_INFO_SCHEMA)
    def get_step_info(self, obj):
        if obj.step:
            # Get process from work_order for process-specific fields
            process = obj.work_order.process if obj.work_order else None
            process_name = process.name if process else None

            # Get step order from ProcessStep if we have a process context
            step_order = None
            is_last_step = False
            if process:
                # Off process.process_steps.all(), which PartsViewSet prefetches.
                process_steps = list(process.process_steps.all())
                ps = min((p for p in process_steps if p.step_id == obj.step_id),
                         key=lambda p: p.order, default=None)
                if ps:
                    step_order = ps.order
                    # Check if this is the last step by comparing with max order
                    is_last_step = ps.order == max(p.order for p in process_steps)

            return {
                'id': obj.step.id,
                'name': obj.step.name,
                'order': step_order,
                'description': obj.step.description,
                'is_last_step': is_last_step,
                'process_name': process_name
            }
        return None

    # Legacy compatibility methods
    @extend_schema_field(serializers.BooleanField())
    def get_has_error(self, obj):
        return self._has_standing_fail(obj.error_reports.all())

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_work_order_erp_id(self, obj):
        return obj.work_order.ERP_id if obj.work_order and obj.work_order.ERP_id else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_part_type_name(self, obj):
        return obj.part_type.name if obj.part_type else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_order_name(self, obj):
        return obj.order.name if obj.order else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_step_name(self, obj):
        return obj.step.name if obj.step else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_step_description(self, obj):
        return obj.step.description if obj.step else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_process_name(self, obj):
        # Prefer work_order's locked process
        if obj.work_order and obj.work_order.process:
            return obj.work_order.process.name
        # Fallback: find approved process for part_type
        if obj.part_type:
            # The version in force: approved (else deprecated), not archived — approving
            # a revision archives its predecessor. After a part type edit the processes
            # follow it to the new version (services.core.version_links).
            process = (obj.part_type.processes
                       .filter(archived=False, status__in=['APPROVED', 'DEPRECATED'])
                       .order_by('status').first())  # 'APPROVED' sorts before 'DEPRECATED'
            if process:
                return process.name
        return None


class PartSelectSerializer(SecureModelMixin):
    """Lightweight part serializer for dropdown/combobox selections"""
    part_type_name = serializers.CharField(source='part_type.name', read_only=True, allow_null=True)

    class Meta:
        model = Parts
        fields = ('id', 'ERP_id', 'part_type', 'part_type_name', 'part_status')


class CustomerPartsSerializer(serializers.ModelSerializer):
    """Customer parts serializer with order info"""
    orders = serializers.SerializerMethodField()

    class Meta:
        model = Parts
        exclude = ['ERP_id', 'work_order']
        depth = 2

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_orders(self, obj):
        """Get order info"""
        if obj.order:
            return {'id': obj.order.id, 'name': obj.order.name, 'status': obj.order.order_status}
        return None


# ===== WORK ORDER SERIALIZERS =====

def _serialize_current_hold(wo):
    """Return {reason, placed_at, placed_by_name, notes, hours_open} or None."""
    holds = getattr(wo, '_open_holds_cache', None)
    if holds is None:
        from Tracker.models import WorkOrderHold
        holds = list(WorkOrderHold.objects.open().filter(
            work_order=wo).select_related('placed_by')[:1])
    if not holds:
        return None
    h = holds[0]
    from django.utils import timezone
    hours_open = (timezone.now() - h.placed_at).total_seconds() / 3600.0 if h.placed_at else None
    placed_by_name = None
    if h.placed_by:
        placed_by_name = (h.placed_by.get_full_name().strip()
                          or h.placed_by.username)
    return {
        'id': str(h.id),
        'reason': h.reason,
        'placed_at': h.placed_at,
        'placed_by_name': placed_by_name,
        'notes': h.notes,
        'expected_clear_at': h.expected_clear_at,
        'hours_open': round(hours_open, 2) if hours_open is not None else None,
    }


def _serialize_hold_history(wo, limit=10):
    """The work order's cleared holds, newest first: why it stopped, who released it,
    and what resolved it."""
    from Tracker.models import WorkOrderHold

    def name(u):
        return (u.get_full_name().strip() or u.username) if u else None
    holds = (WorkOrderHold.objects  # tenant-safe: keyed to an in-tenant work order
             .filter(work_order=wo, cleared_at__isnull=False, is_voided=False)
             .select_related('placed_by', 'cleared_by', 'cleared_authorized_by')
             .order_by('-cleared_at')[:limit])
    return [{
        'id': str(h.id), 'reason': h.reason, 'notes': h.notes,
        'placed_at': h.placed_at, 'placed_by_name': name(h.placed_by),
        'cleared_at': h.cleared_at, 'cleared_by_name': name(h.cleared_by),
        # The supervisor who signed in for a clearer who may not clear holds.
        'cleared_authorized_by_name': name(h.cleared_authorized_by),
        'clear_notes': h.clear_notes,
    } for h in holds]


class WorkOrderListSerializer(SecureModelMixin):
    """Lightweight serializer for work order list views - avoids N+1 queries."""
    related_order_info = serializers.SerializerMethodField()
    parts_count = serializers.SerializerMethodField()
    qa_progress = serializers.SerializerMethodField()
    process_info = serializers.SerializerMethodField()
    completed_parts_count = serializers.SerializerMethodField()
    current_hold = serializers.SerializerMethodField()
    parent_workorder_id = serializers.UUIDField(read_only=True, allow_null=True)
    child_count = serializers.SerializerMethodField()

    class Meta:
        model = WorkOrder
        fields = (
            'id', 'ERP_id', 'workorder_status', 'priority', 'quantity', 'related_order', 'order_line', 'related_order_info',
            'process', 'process_info', 'expected_completion', 'true_completion',
            'expected_duration', 'true_duration', 'notes', 'parts_count', 'qa_progress',
            'completed_parts_count', 'current_hold', 'released_at',
            'parent_workorder_id', 'split_reason', 'split_at', 'child_count',
            'short_closed', 'short_close_reason',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = (
            'created_at', 'updated_at', 'related_order_info', 'parts_count', 'qa_progress', 'process_info',
            'completed_parts_count', 'current_hold',
            # Release goes through its own gated endpoint, never a PATCH — and a list
            # view needs to SHOW release state (a WO list can't otherwise tell an
            # authorized order from a queued one).
            'released_at',
            'parent_workorder_id', 'split_reason', 'split_at', 'child_count',
        )

    @extend_schema_field(serializers.IntegerField())
    def get_child_count(self, obj):
        if hasattr(obj, '_child_count'):
            return obj._child_count
        return obj.child_workorders.count()

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_current_hold(self, obj):
        return _serialize_current_hold(obj)

    @extend_schema_field(serializers.IntegerField())
    def get_completed_parts_count(self, obj):
        if hasattr(obj, '_completed_parts_count'):
            return obj._completed_parts_count
        return obj.parts.filter(part_status__in=status_meaning.COUNTS_COMPLETED).count()

    @extend_schema_field(_PROCESS_INFO_SCHEMA)
    def get_process_info(self, obj):
        if obj.process:
            return {'id': obj.process.id, 'name': obj.process.name, 'version': obj.process.version,
                    'part_type': obj.process.part_type_id}   # a rework split's picker filters by it
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_related_order_info(self, obj):
        if obj.related_order:
            order = obj.related_order
            return {
                'id': order.id,
                # The number, so a picker can show "ORD-… · name" for the order already set.
                'order_number': order.order_number,
                'name': order.name,
                'status': order.order_status,
                'customer': {
                    'id': order.customer.id,
                    'username': order.customer.username,
                    'first_name': order.customer.first_name,
                    'last_name': order.customer.last_name,
                    'email': order.customer.email,
                } if order.customer else None,
                'company': {
                    'id': order.company.id,
                    'name': order.company.name,
                } if order.company else None,
            }
        return None

    @extend_schema_field(serializers.IntegerField())
    def get_parts_count(self, obj):
        # Use prefetched count if available, otherwise query
        if hasattr(obj, '_parts_count'):
            return obj._parts_count
        return obj.parts.count()

    @extend_schema_field(serializers.DictField())
    def get_qa_progress(self, obj):
        """Return QA progress as completed/required counts."""
        # Use annotated values if available from optimized queryset
        if hasattr(obj, '_qa_required') and hasattr(obj, '_qa_completed'):
            return {
                'required': obj._qa_required,
                'completed': obj._qa_completed,
            }

        # Fallback to queries - only count active parts (exclude SCRAPPED/CANCELLED)
        # This matches the QA detail page filter for consistency
        parts = obj.parts.filter(part_status__in=status_meaning.QA_ACTIVE)
        required = parts.filter(requires_sampling=True).count()
        # Completed = passed at its current step, this visit (services/qms/qa_status.py)
        from Tracker.services.qms.qa_status import with_qa_passed
        completed = with_qa_passed(parts.filter(requires_sampling=True)).filter(_qa_passed=True).count()

        return {
            'required': required,
            'completed': completed,
        }


class WorkOrderPriorityChangeSerializer(serializers.Serializer):
    """One priority change and why (services/mes/work_order.priority_changes)."""
    from_priority = serializers.CharField()
    to_priority = serializers.CharField()
    reason = serializers.CharField()
    changed_by = serializers.CharField(allow_null=True)
    changed_at = serializers.DateTimeField()


def _has_live_units(work_order) -> bool:
    """Whether the work order has units on its routing — any part not archived,
    cancelled or scrapped, started or not. Once it has, its process is fixed: changing it
    goes through a process change, which moves the parts."""
    return work_order.parts.filter(archived=False).exclude(  # tenant-safe: reverse FK from an in-tenant row
        part_status__in=status_meaning.DISCARDED).exists()


class WorkOrderSerializer(SecureModelMixin, BulkOperationsMixin):
    """Full work order serializer for detail views"""
    # Changing priority (expediting is setting it to Urgent) takes a reason, like hold,
    # scrap and reject do; it's recorded with the change. Not needed on create.
    start_refusal = serializers.SerializerMethodField()
    priority_reason = serializers.CharField(
        write_only=True, required=False, allow_blank=True,
        help_text="Why the priority is changing. Required when an edit changes it.")
    priority_changes = serializers.SerializerMethodField()
    related_order_info = serializers.SerializerMethodField()
    parts_summary = serializers.SerializerMethodField()
    related_order_detail = serializers.SerializerMethodField()
    process_info = serializers.SerializerMethodField()
    current_hold = serializers.SerializerMethodField()
    hold_history = serializers.SerializerMethodField(
        help_text="Cleared holds, newest first, with who released them and what resolved them.")
    parent_workorder_id = serializers.UUIDField(read_only=True, allow_null=True)
    child_count = serializers.SerializerMethodField()
    # The process can't be changed once the work order has units on its routing; the
    # edit form shows it read-only then (the same rule update() enforces).
    process_locked = serializers.SerializerMethodField()

    @extend_schema_field(serializers.BooleanField())
    def get_process_locked(self, obj):
        return _has_live_units(obj)

    # A teardown WO's subjects are cores, not parts, so a control page that renders
    # only parts shows an empty job. Detail only — on a list this would be an N+1 per
    # row, which is the whole reason WorkOrderListSerializer exists.
    cores = serializers.SerializerMethodField()

    related_order = TenantScopedPrimaryKeyRelatedField(queryset=Orders.unscoped.all(), required=False, allow_null=True)

    @extend_schema_field(WorkOrderCoreSerializer(many=True))
    def get_cores(self, obj):
        # A core's step is its part's (a core is a part).
        qs = obj.cores.filter(archived=False).select_related('customer', 'part__step')
        return WorkOrderCoreSerializer(qs, many=True).data

    @extend_schema_field(WorkOrderPriorityChangeSerializer(many=True))
    def get_priority_changes(self, obj):
        from Tracker.services.mes.work_order import priority_changes
        return WorkOrderPriorityChangeSerializer(priority_changes(obj), many=True).data

    def validate(self, attrs):
        attrs = super().validate(attrs)
        new = attrs.get('priority')
        if (self.instance is not None and new is not None and new != self.instance.priority
                and not (attrs.get('priority_reason') or '').strip()):
            raise serializers.ValidationError(
                {'priority_reason': 'Say why the priority is changing.'})
        return attrs

    def create(self, validated_data):
        validated_data.pop('priority_reason', None)  # a new job's first priority isn't a change
        # `quantity` is parts started, and a work order made here has none yet — the
        # model's default of 1 read "1 part started" with no parts. Parts added later
        # raise it (Add Parts, make-up).
        validated_data.setdefault('quantity', 0)
        # No job for an RFI, with units or without (plan_work_order's rule).
        from Tracker.services.mes.work_order import order_work_refusal
        if (why := order_work_refusal(validated_data.get('related_order'))):
            raise serializers.ValidationError({'related_order': why})
        # Naming the order but no line: the job is the order's line's work when there's
        # exactly one it can be (services/mes/order_line.line_for_new_work_order).
        if validated_data.get('related_order') and not validated_data.get('order_line'):
            from Tracker.services.mes.order_line import CannotPlan, line_for_new_work_order
            try:
                validated_data['order_line'] = line_for_new_work_order(
                    validated_data['related_order'], validated_data.get('process'))
            except CannotPlan as e:
                raise serializers.ValidationError({'order_line': str(e)})
        if validated_data['quantity'] > 0:
            return self._create_with_units(validated_data)
        work_order = super().create(validated_data)
        # A job for an order is a change to it, units or not (job_changed_order).
        from Tracker.services.mes.work_order import job_changed_order
        job_changed_order(work_order, None)
        return work_order

    def _create_with_units(self, validated_data):
        """A quantity on create starts that many units at the process's first step,
        through plan_work_order — the service Plan N on an order line uses — so a job
        made here is the same as one planned from a line (user ruling 2026-11-19). It
        makes the parts and explodes the BOM; the remaining fields are set on the job."""
        from Tracker.services.mes.work_order import plan_work_order
        process = validated_data.get('process')
        if process is None:
            raise serializers.ValidationError({'process': "Pick the process the units will run."})
        request = self.context.get('request')
        try:
            wo = plan_work_order(
                tenant=validated_data['tenant'], process=process,
                quantity=validated_data['quantity'], user=getattr(request, 'user', None),
                erp_id=validated_data.get('ERP_id') or None,
                priority=validated_data.get('priority'),
                expected_start=validated_data.get('expected_start'),
                expected_completion=validated_data.get('expected_completion'),
                # The order it's for, at creation: its units are the order's from birth.
                related_order=validated_data.get('related_order'),
                order_line=validated_data.get('order_line'))
        except ValueError as e:
            raise serializers.ValidationError({'quantity': str(e)})
        planned = {'tenant', 'process', 'quantity', 'ERP_id', 'priority',
                   'expected_start', 'expected_completion', 'workorder_status',
                   'related_order', 'order_line'}
        rest = {k: v for k, v in validated_data.items() if k not in planned}
        for k, v in rest.items():
            setattr(wo, k, v)
        if rest:
            wo.save(update_fields=list(rest))
        return wo

    def update(self, instance, validated_data):
        """Priority goes through change_priority, which records the reason; the rest
        saves as before. Quantity is the units on the job, so it changes only through
        the paths that make or cancel units (Add parts, make-up, reduce) — never as a
        bare number."""
        from Tracker.services.mes.work_order import change_priority
        new_process = validated_data.get('process', instance.process)
        if new_process != instance.process and _has_live_units(instance):
            # Its units sit on the old routing's steps (from the moment they're made,
            # started or not); a bare swap stranded them there (audit 2026-11-24).
            raise serializers.ValidationError({'process': (
                "This work order has units on its routing; change its routing through a "
                "process change, which moves its parts.")})
        if 'quantity' in validated_data and validated_data['quantity'] != instance.quantity:
            raise serializers.ValidationError({'quantity': (
                "Change a work order's units with Add parts, make-up or reduce on the "
                "work order — the quantity follows them.")})
        validated_data.pop('quantity', None)
        reason = validated_data.pop('priority_reason', '')
        old_order_id = instance.related_order_id
        # Moved to another order: one it can be planned for, and never left pegged to the
        # old order's line — its units counted on both orders.
        from Tracker.services.mes.work_order import order_work_refusal
        new_order = validated_data.get('related_order', instance.related_order)
        if getattr(new_order, 'id', None) != old_order_id and (why := order_work_refusal(new_order)):
            raise serializers.ValidationError({'related_order': why})
        line = validated_data.get('order_line', instance.order_line)
        if line is not None and line.order_id != getattr(new_order, 'id', None):
            if 'order_line' in validated_data:
                raise serializers.ValidationError({'order_line': "That line is on another order."})
            validated_data['order_line'] = None
        new_priority = validated_data.pop('priority', None)
        if new_priority is not None and new_priority != instance.priority:
            request = self.context.get('request')
            try:
                change_priority(instance, new_priority, reason=reason,
                                user=getattr(request, 'user', None))
            except ValueError as e:
                raise serializers.ValidationError({'priority': str(e)})
        work_order = super().update(instance, validated_data)
        from Tracker.services.mes.work_order import job_changed_order
        job_changed_order(work_order, old_order_id)
        return work_order

    class Meta:
        model = WorkOrder
        fields = (
        'id', 'ERP_id', 'workorder_status', 'priority', 'quantity', 'target_good_quantity',
        'related_order', 'order_line', 'related_order_info', 'related_order_detail',
        'process', 'process_info', 'expected_start', 'expected_completion', 'expected_duration', 'true_completion', 'true_duration',
        'notes', 'parts_summary', 'current_hold', 'hold_history',
        'released_at', 'released_by', 'release_override_reason',
        'parent_workorder_id', 'split_reason', 'split_at', 'child_count', 'cores',
        'priority_reason', 'priority_changes',
        'short_closed', 'short_close_reason', 'short_closed_by', 'short_closed_at',
        'short_close_returned_quantity', 'start_refusal', 'process_locked',
        'created_at', 'updated_at', 'archived')
        read_only_fields = (
            'created_at', 'updated_at', 'related_order_info', 'parts_summary', 'related_order_detail',
            'process_info', 'current_hold', 'hold_history', 'cores',
            # Release is an authorization act with its own gated endpoints — never a
            # plain PATCH, or the readiness check and the override record are bypassed.
            'released_at', 'released_by', 'release_override_reason',
            'parent_workorder_id', 'split_reason', 'split_at', 'child_count',
            # Short-close is its own action (scrap or move every unfinished unit).
            'short_closed', 'short_close_reason', 'short_closed_by', 'short_closed_at',
            'short_close_returned_quantity', 'start_refusal',
            # The order quantity (good parts owed), set when the job is planned; shown
            # beside `quantity`, the parts started. Read-only here — not a new behaviour.
            'target_good_quantity')

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_start_refusal(self, obj):
        """Why work can't start on this order now (held, cancelled, completed), or null."""
        from Tracker.services.mes.work_order import start_refusal
        return start_refusal(obj)

    def validate_process(self, value):
        # New work runs only an approved process in force — never a draft, a superseded
        # version, or a temporary change's version (that runs only the work orders change
        # control moved onto it). A work order already on one keeps it.
        from Tracker.services.mes.work_order import new_work_refusal
        changing = self.instance is None or getattr(self.instance, 'process_id', None) != getattr(value, 'pk', None)
        refusal = new_work_refusal(value) if changing else None
        if refusal:
            raise serializers.ValidationError(refusal)
        return value

    def validate_workorder_status(self, value):
        # A new work order starts Pending. Every other status is reached by its own
        # path — In progress by the work, On hold through a hold record, Completed by
        # the work or a short close, Cancelled by Cancel — so a create can't skip them.
        if self.instance is None:
            if value and value != WorkOrderStatus.PENDING:
                raise serializers.ValidationError(
                    "A new work order starts as Pending. Hold, cancel or complete it "
                    "afterwards with its own action.")
            return value
        # On an edit, status isn't a field you set: each move has its action
        # (hold / clear hold / cancel) or follows the work. See manual_status_refusal.
        if self.instance is not None:
            from Tracker.services.mes.work_order import manual_status_refusal
            refusal = manual_status_refusal(self.instance.workorder_status, value)
            if refusal:
                raise serializers.ValidationError(refusal)
        return value

    @extend_schema_field(serializers.IntegerField())
    def get_child_count(self, obj):
        if hasattr(obj, '_child_count'):
            return obj._child_count
        return obj.child_workorders.count()

    @extend_schema_field(inline_serializer(name='WorkOrderHoldHistoryItem', many=True, fields={
        'id': serializers.CharField(), 'reason': serializers.CharField(),
        'notes': serializers.CharField(), 'placed_at': serializers.DateTimeField(),
        'placed_by_name': serializers.CharField(allow_null=True),
        'cleared_at': serializers.DateTimeField(),
        'cleared_by_name': serializers.CharField(allow_null=True),
        'cleared_authorized_by_name': serializers.CharField(allow_null=True),
        'clear_notes': serializers.CharField()}))
    def get_hold_history(self, obj):
        return _serialize_hold_history(obj)

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_current_hold(self, obj):
        return _serialize_current_hold(obj)

    @extend_schema_field(_PROCESS_INFO_SCHEMA)
    def get_process_info(self, obj):
        if obj.process:
            return {'id': obj.process.id, 'name': obj.process.name, 'version': obj.process.version,
                    'part_type': obj.process.part_type_id}   # a rework split's picker filters by it
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_related_order_info(self, obj):
        if obj.related_order:
            return {'id': obj.related_order.id, 'order_number': obj.related_order.order_number,
                    'name': obj.related_order.name,
                    'status': obj.related_order.order_status,
                    'customer': obj.related_order.customer.username if obj.related_order.customer else None}
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_related_order_detail(self, obj):
        if obj.related_order:
            return OrdersSerializer(obj.related_order, context=self.context).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_parts_summary(self, obj):
        parts = obj.parts.all()

        # Parts needing QA: the one rule (qa_status.needing_qa).
        from Tracker.services.qms.qa_status import needing_qa
        needs_qa_parts = needing_qa(parts)
        return {'total': parts.count(), 'requiring_qa': needs_qa_parts.count(),
                # The table's, as parts_completed reads it (pattern search 12/17, 6).
                'completed': parts.filter(part_status__in=status_meaning.COUNTS_COMPLETED).count(),
                'in_progress': parts.filter(part_status=PartsStatus.IN_PROGRESS).count(),
                'pending': parts.filter(part_status=PartsStatus.PENDING).count()}


# ===== DIGITAL TRAVELER SERIALIZERS =====

# quality_status value-sets. A step (or its summary) can be CONDITIONAL; a batch
# cycle can only pass or fail. Named so the two distinct sets get stable, distinct
# OpenAPI enum components (see ENUM_NAME_OVERRIDES in settings) instead of a
# hash-resolved collision.
STEP_QUALITY_STATUSES = ['PASS', 'FAIL', 'CONDITIONAL', 'REPAIR']
BATCH_CYCLE_QUALITY_STATUSES = ['PASS', 'FAIL']


# --- Work Order Step Summary (lightweight) ---

class StepSummarySerializer(serializers.Serializer):
    """Lightweight step summary for work order overview"""
    step_id = serializers.UUIDField()
    step_name = serializers.CharField()
    step_order = serializers.IntegerField()
    status = serializers.ChoiceField(choices=['COMPLETED', 'IN_PROGRESS', 'PENDING', 'SKIPPED'])
    started_at = serializers.DateTimeField(allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)
    duration_seconds = serializers.IntegerField(allow_null=True)
    operator_name = serializers.CharField(allow_null=True)
    quality_status = serializers.ChoiceField(choices=STEP_QUALITY_STATUSES, allow_null=True)
    parts_at_step = serializers.IntegerField()
    parts_completed = serializers.IntegerField()
    parts_reached = serializers.IntegerField()
    measurement_count = serializers.IntegerField()
    defect_count = serializers.IntegerField()
    attachment_count = serializers.IntegerField()
    is_outside_process = serializers.BooleanField()
    parts_at_supplier = serializers.IntegerField()


class WorkOrderStepHistoryResponseSerializer(serializers.Serializer):
    """Response for GET /api/WorkOrders/{id}/step_history/"""
    work_order_id = serializers.UUIDField()
    process_name = serializers.CharField(allow_null=True)
    total_parts = serializers.IntegerField()
    step_history = StepSummarySerializer(many=True)


# --- Part Traveler (detailed) ---

class TravelerOperatorSerializer(serializers.Serializer):
    """Operator info for part traveler"""
    id = serializers.IntegerField()
    name = serializers.CharField()
    employee_id = serializers.CharField(allow_null=True)


class TravelerApprovalSerializer(serializers.Serializer):
    """Approval info for part traveler"""
    id = serializers.IntegerField()
    name = serializers.CharField()
    approved_at = serializers.DateTimeField()


class TravelerEquipmentSerializer(serializers.Serializer):
    """Equipment used at a step"""
    id = serializers.UUIDField()
    name = serializers.CharField()
    role = serializers.CharField()
    calibration_due = serializers.DateField(allow_null=True)


class TravelerMeasurementSerializer(serializers.Serializer):
    """Measurement result for part traveler"""
    definition_id = serializers.UUIDField()
    label = serializers.CharField()
    nominal = serializers.FloatField(allow_null=True)
    upper_tol = serializers.FloatField(allow_null=True)
    lower_tol = serializers.FloatField(allow_null=True)
    actual_value = serializers.FloatField(allow_null=True)
    unit = serializers.CharField(allow_null=True)
    passed = serializers.BooleanField()
    recorded_at = serializers.DateTimeField()
    recorded_by = serializers.CharField(allow_null=True)


class TravelerDefectSerializer(serializers.Serializer):
    """Defect found at a step"""
    error_type_id = serializers.UUIDField(allow_null=True)
    error_name = serializers.CharField()
    severity = serializers.CharField(allow_null=True)
    disposition = serializers.CharField(allow_null=True)


class TravelerMaterialSerializer(serializers.Serializer):
    """Material used at a step"""
    material_name = serializers.CharField()
    lot_number = serializers.CharField(allow_null=True)
    quantity = serializers.FloatField()


class TravelerAttachmentSerializer(serializers.Serializer):
    """Attachment for part traveler"""
    id = serializers.UUIDField()
    file_name = serializers.CharField()
    file_url = serializers.CharField()
    uploaded_at = serializers.DateTimeField()
    classification = serializers.CharField(allow_null=True)


class TravelerBatchMeasurementSerializer(serializers.Serializer):
    """A cycle-level reading (wash temp, bath pH) taken once for the whole load."""
    label = serializers.CharField()
    nominal = serializers.FloatField(allow_null=True)
    upper_tol = serializers.FloatField(allow_null=True)
    lower_tol = serializers.FloatField(allow_null=True)
    unit = serializers.CharField(allow_null=True)
    actual_value = serializers.FloatField(allow_null=True)
    passed = serializers.BooleanField(allow_null=True)
    recorded_at = serializers.DateTimeField(allow_null=True)


class TravelerBatchCycleSerializer(serializers.Serializer):
    """A batch cycle this part shared at this step (heat-treat / wash / plating).

    The reading and verdict belong to the whole load, not to this part — this
    is the read side of the BatchExecution model: "this measurement came from
    the cycle you rode in with N other parts", without the audit lie of
    attributing a shared cycle value to one part.
    """
    batch_id = serializers.UUIDField()
    started_at = serializers.DateTimeField(allow_null=True)
    sealed_at = serializers.DateTimeField(allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)
    part_count = serializers.IntegerField()
    quality_status = serializers.ChoiceField(choices=BATCH_CYCLE_QUALITY_STATUSES, allow_null=True)
    measurements = TravelerBatchMeasurementSerializer(many=True)


class TravelerTrainingOverrideSerializer(serializers.Serializer):
    """A supervisor pushing an operator who wasn't qualified through the training gate —
    the competence evidence an auditor asks for (AS9100 7.2), one per overridden visit."""
    execution_id = serializers.UUIDField()
    visit_number = serializers.IntegerField()
    # Flagged for QA review as given wrongly; the override itself stands.
    flagged = serializers.BooleanField()
    flag_reason = serializers.CharField(allow_blank=True)
    flagged_by_name = serializers.CharField(allow_blank=True)
    flagged_at = serializers.DateTimeField(allow_null=True)
    worker_name = serializers.CharField(allow_blank=True)
    authorized_by_name = serializers.CharField(allow_blank=True)
    reason = serializers.CharField(allow_blank=True)
    at = serializers.DateTimeField(allow_null=True)
    missing_training = serializers.ListField(child=serializers.CharField())


class TravelerStepEntrySerializer(serializers.Serializer):
    """Full step entry in the part traveler history"""
    step_id = serializers.UUIDField()
    step_name = serializers.CharField()
    step_order = serializers.IntegerField()
    # The executions behind this row, oldest visit first. A row is per-step, so
    # rework collapses several executions into it — the caller needs all of
    # them to look up the substep completions recorded at this step.
    step_execution_ids = serializers.ListField(child=serializers.UUIDField())
    # Counts rather than the rows themselves: the collapsed traveler row needs
    # to know whether there is anything to open, and whether any of it was
    # retracted, without pulling every completion for every step.
    completion_count = serializers.IntegerField()
    voided_completion_count = serializers.IntegerField()
    visit_number = serializers.IntegerField(default=1)
    status = serializers.ChoiceField(choices=['COMPLETED', 'IN_PROGRESS', 'PENDING', 'SKIPPED'])

    started_at = serializers.DateTimeField(allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)
    duration_seconds = serializers.IntegerField(allow_null=True)

    operator = TravelerOperatorSerializer(allow_null=True)
    approved_by = TravelerApprovalSerializer(allow_null=True)

    equipment_used = TravelerEquipmentSerializer(many=True)
    measurements = TravelerMeasurementSerializer(many=True)
    quality_status = serializers.ChoiceField(choices=STEP_QUALITY_STATUSES, allow_null=True)
    defects_found = TravelerDefectSerializer(many=True)
    materials_used = TravelerMaterialSerializer(many=True)
    attachments = TravelerAttachmentSerializer(many=True)
    batch_cycles = TravelerBatchCycleSerializer(many=True)
    training_overrides = TravelerTrainingOverrideSerializer(many=True)


class PartTravelerResponseSerializer(serializers.Serializer):
    """Response for GET /api/Parts/{id}/traveler/"""
    part_id = serializers.UUIDField()
    part_erp_id = serializers.CharField()
    work_order_id = serializers.UUIDField(allow_null=True)
    process_name = serializers.CharField(allow_null=True)
    current_step_id = serializers.UUIDField(allow_null=True)
    current_step_name = serializers.CharField(allow_null=True)
    part_status = serializers.CharField()
    traveler = TravelerStepEntrySerializer(many=True)


# ===== STEP AND PROCESS SERIALIZERS =====

class StepTimingSerializer(serializers.ModelSerializer):
    """The step's time elements — what the scheduler and RCCP size everything from.

    Nested on the step rather than exposed as its own resource: `StepTiming.step` is a
    OneToOne, and a planner sets cycle and setup in the same place they set
    `labor_model` and the outside-process fields.
    """

    class Meta:
        model = StepTiming
        fields = ('setup_minutes', 'cycle_time_minutes', 'load_unload_per_piece',
                  'attention_type', 'external_setup_minutes', 'first_piece_buyoff_minutes')


class StepProcessRefSerializer(serializers.Serializer):
    """A process version a step is part of."""
    id = serializers.UUIDField()
    name = serializers.CharField()
    version = serializers.IntegerField()
    status = serializers.CharField()
    is_current_version = serializers.BooleanField()


class StepGateSerializer(serializers.Serializer):
    """One of a step's gates (a StepRequirement row): the gate's code, its order, and
    the settings its kind has. Stage and escape come from the registry."""
    gate = serializers.ChoiceField(choices=StepGateKind.choices)
    order = serializers.IntegerField(required=False)
    fpi_scope = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    fpi_quantity = serializers.IntegerField(required=False, min_value=1,
                                            help_text="first_piece: how many parts make up the first piece")
    qa_assurance = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    revisit_assignment = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    revisit_role = serializers.UUIDField(required=False, allow_null=True, source='revisit_role_id')


class _StepGateFieldsMixin(serializers.Serializer):
    """The old flag names answered from the step's gate rows (read-only), for the
    screens that only show them. The rows themselves are `gates`."""
    requires_qa_signoff = serializers.BooleanField(read_only=True)
    qa_signoff_assurance = serializers.CharField(read_only=True)
    requires_first_piece_inspection = serializers.BooleanField(read_only=True)
    fpi_scope = serializers.CharField(read_only=True)
    block_on_quarantine = serializers.BooleanField(read_only=True)
    block_on_measurement_failure = serializers.BooleanField(read_only=True)
    revisit_assignment = serializers.CharField(read_only=True)
    revisit_role = serializers.UUIDField(read_only=True, allow_null=True, source='revisit_role_id')


class StepsSerializer(_StepGateFieldsMixin, SecureModelMixin):
    """
    Steps serializer - represents step node properties.

    Steps are now independent entities that can be shared across process versions.
    Ordering and routing are defined in ProcessStep and StepEdge tables.

    Versioning (leaf-style): Steps have no DRAFT/APPROVED status lifecycle, so
    content edits are routed through `create_new_version` automatically. Only
    `archived` bypasses versioning (archive-in-place).
    """
    part_type_info = serializers.SerializerMethodField()
    part_type_name = serializers.CharField(source="part_type.name", read_only=True, allow_null=True)
    work_center_name = serializers.CharField(source="work_center.name", read_only=True, allow_null=True)
    # Tenant-scoped (another company's tooling is refused); built on `.unscoped` because a
    # module-level `.objects` queryset needs a tenant context at import.
    required_tooling = TenantScopedPrimaryKeyRelatedField(
        queryset=Fixture.unscoped.all(),
        many=True, required=False,
        help_text="Pooled tooling this step needs — controlled content: changed in a draft.")
    # A raw material's receiving plan carries the material, not a part type.
    material_name = serializers.CharField(source="material.name", read_only=True, allow_null=True)
    timing = StepTimingSerializer(required=False, allow_null=True)
    # The process versions using this step row. A row is shared by a process, its
    # later versions and its duplicates (that sharing is what keeps each version's
    # routing as it was), so a content edit has to name the process it is for —
    # editors send people to the process rather than editing the row bare.
    processes = serializers.SerializerMethodField()
    # Why this revision exists. Write-only: it belongs to the version record, not to
    # the step. Optional — `update` falls back to a synthesized note rather than
    # refusing the edit, which is what used to happen.
    change_description = serializers.CharField(
        write_only=True, required=False, allow_blank=True,
        help_text="Reason for this revision, recorded on the new version "
                  "(ISO 9001 4.4 / IATF 16949 8.5.6.1).")
    # The step's gates (StepRequirement rows) — the whole list on write. A gate left
    # out no longer applies. Omitted: a new step gets the floor, an edit keeps them.
    gates = StepGateSerializer(many=True, required=False, source='gate_rows')

    # Fields whose edits are metadata-only and should NOT trigger a new version.
    # operation_number is a shop-floor routing label, not process behaviour — a
    # quick edit shouldn't fork a new Step version. work_center is routing
    # metadata (which surface the step lands on), not step behaviour — same
    # reasoning; a reassignment shouldn't fork the Step (see
    # Documents/WORK_CENTER_DESIGN.md).
    _NON_VERSIONING_FIELDS = frozenset({'archived', 'operation_number', 'work_center'})

    class Meta:
        model = Steps
        fields = (
            'id', 'name', 'operation_number', 'expected_duration', 'description', 'block_on_quarantine',
            'block_on_measurement_failure',
            'requires_qa_signoff', 'qa_signoff_assurance', 'sampling_required', 'min_sampling_rate', 'pass_threshold',
            # First Piece Inspection
            'requires_first_piece_inspection',
            'part_type', 'part_type_info', 'part_type_name', 'material', 'material_name',
            # Work-center routing (Documents/WORK_CENTER_DESIGN.md)
            'work_center', 'work_center_name',
            # Workflow engine - step type
            'step_type',
            # Repair node (reman): the repair code this step carries out
            'repair_code',
            # Outside processing (subcontract op — Flow B)
            'is_outside_process', 'outside_supplier', 'outside_special_process',
            'outside_process_lead_days',
            # Workflow engine - branching type (edges defined separately in StepEdge)
            'is_decision_point', 'decision_type',
            # Workflow engine - terminal
            'is_terminal', 'terminal_status',
            # Workflow engine - cycle control
            'max_visits', 'revisit_assignment', 'revisit_role',
            # The step's gates (writable); the flag names above are read from them.
            'gates', 'fpi_scope',
            # DWI substep sequencing (Phase 1)
            'sequencing_mode',
            # Expected scrap fraction at this step (null = inherit process default)
            'scrap_rate',
            # Whether this step consumes crew at all (null = inherit the tenant default).
            # WHO may run it is decided by the step's training requirements, not here.
            'labor_model',
            # Time elements the scheduler and RCCP size work from (nested one-to-one)
            'timing',
            # Pooled tooling this step needs (10b): controlled content, like the gates.
            'required_tooling',
            # Process versions using this step row (read-only)
            'processes',
            # Write-only; recorded on the new version, not on the step.
            'change_description',
            # Timestamps
            'created_at', 'updated_at', 'archived',
            # Versioning. `is_current_version` is exposed because the list
            # endpoint spans versions: callers that want the live routing have
            # to be able to tell a current Step from a superseded one. Without
            # it, StationDialog's `s.is_current_version !== false` filter read
            # `undefined !== false` on every row -- always true -- so the
            # station's step list silently included every historical version.
            'version', 'is_current_version',
        )
        read_only_fields = (
            'created_at', 'updated_at', 'part_type_info', 'part_type_name',
            'work_center_name', 'version', 'is_current_version',
            # Set only by creating a raw material's receiving plan
            # (`create_receiving_plan`), never by editing a step.
            'material', 'material_name',
        )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # The old gate flags are read-only now: sent on a write they were silently
        # ignored, where the process save refuses them. One contract for both.
        from Tracker.services.mes.processes import _RETIRED_GATE_KEYS
        data = self.initial_data if isinstance(getattr(self, 'initial_data', None), dict) else {}
        retired = [k for k in _RETIRED_GATE_KEYS if k in data]
        if retired:
            raise serializers.ValidationError({
                k: "No longer a step field: send the step's `gates` list instead." for k in retired})
        # `part_type` is nullable for one kind of step only — a raw material's
        # receiving plan. Anywhere else, clearing it would reach the database's
        # check constraint as a 500.
        if 'part_type' in attrs and attrs['part_type'] is None:
            if self.instance is None or self.instance.material_id is None:
                raise serializers.ValidationError({'part_type': 'A step needs its part type.'})
        from rest_framework.exceptions import PermissionDenied
        from Tracker.services.mes.steps import sampling_change_refusal
        request = self.context.get('request')
        refusal = sampling_change_refusal(getattr(request, 'user', None), self.instance, attrs)
        if refusal:
            raise PermissionDenied(refusal)
        return attrs

    @extend_schema_field(StepProcessRefSerializer(many=True))
    def get_processes(self, obj):
        # Reads the viewset's prefetch of process_memberships__process.
        procs = [m.process for m in obj.process_memberships.all() if not m.process.archived]
        procs.sort(key=lambda p: (not p.is_current_version, p.name, -p.version))
        return [{'id': p.id, 'name': p.name, 'version': p.version, 'status': p.status,
                 'is_current_version': p.is_current_version} for p in procs]

    def update(self, instance, validated_data):
        """Route content edits through `create_new_version`; let archive
        toggles through as a plain save.

        When the client supplies `?process=<uuid>` (the PCR-DRAFT editing
        flow), pass the Process to `create_new_step_version` so it can
        flip that process's ProcessStep junction to the new Step row.
        Other process versions referencing the old Step row are
        unaffected — that's how multi-PCR isolation works.
        """
        from Tracker.services.core.versioning import apply_versioned_update
        # `timing` is a nested one-to-one on a different model, so it can't ride through
        # apply_versioned_update with the scalar fields. Pull it out first, then write it
        # to whatever row comes back — a version fork returns a NEW step, and the timing
        # must land on that one or the edit silently applies to a superseded row.
        timing_data = validated_data.pop('timing', serializers.empty)
        # The gates are rows, not step fields: out of the scalar update, and a change to
        # them is a content change — it versions the step like any other.
        gates = validated_data.pop('gate_rows', serializers.empty)
        from Tracker.services.mes.step_gates import gate_signature
        gates_changed = gates is not serializers.empty and (
            gate_signature(gates) != gate_signature(instance.gate_rows))
        # Required tooling is a set on the row (10b): out of the scalar update like the
        # gates, and a change to it is a content change that versions the step.
        tooling = validated_data.pop('required_tooling', serializers.empty)
        tooling_changed = tooling is not serializers.empty and (
            {t.pk for t in tooling} != set(instance.required_tooling.values_list('pk', flat=True)))
        gates_changed = gates_changed or tooling_changed

        # `create_new_step_version` requires a change_description (ISO 9001 4.4 /
        # IATF 16949 8.5.6.1) and this serializer never supplied one, so EVERY content
        # edit through it raised — the step admin form returned a 500 on saving a
        # description. The process-flow editor was unaffected because its graph save
        # synthesizes one of its own; only this surface was broken.
        #
        # Accepted from the client when offered, so an author can say what changed, and
        # otherwise synthesized the same way the graph save does. A generic note that
        # names the surface beats refusing the edit.
        change_description = validated_data.pop('change_description', None)
        version_kwargs = {
            'change_description': (change_description or '').strip() or 'Edited from the step form',
            'user': getattr(self.context.get('request'), 'user', None),
        }
        process = self._resolve_editing_process()
        if tooling_changed and process is not None and process.status != 'DRAFT':
            # The tooling a step needs changes through a process change (10b).
            raise serializers.ValidationError({'required_tooling': [
                f"{instance.name} belongs to an approved process ({process.name} v{process.version}) "
                f"— change its tooling through a process change."]})
        content_edit = bool(set(validated_data) - self._NON_VERSIONING_FIELDS) or gates_changed
        if process is not None:
            version_kwargs['process'] = process
        elif content_edit and instance.process_memberships.filter(
                process__archived=False).exists():
            # Refused as the step form refuses it (user decision 2026-10-29): with no
            # process to version for, the edit minted a new current row that no process
            # used. A step in a process changes in that process — a draft, or a PCR.
            raise serializers.ValidationError(
                "This step is part of a process. Its content is edited there, so every other "
                "version of the process keeps the step as it was. Timing can still be "
                "changed here.")
        # Already the draft's own copy — no other process version uses this row: edit it
        # in place. Forking it again on every save left each replaced copy behind as an
        # orphan, still listed with editable machines (10b walk, 2026-11-16). A step
        # shared with any other version still forks, so every other version keeps it.
        # The same test as the process editor's save (steps.step_for_draft).
        from Tracker.services.mes.steps import step_used_elsewhere
        own_draft_step = (
            process is not None and process.status == 'DRAFT'
            and process.process_steps.filter(step=instance).exists()
            and not step_used_elsewhere(instance, process))
        if own_draft_step:
            updated = super().update(instance, validated_data) if validated_data else instance
        elif gates_changed and not set(validated_data) - self._NON_VERSIONING_FIELDS:
            # Only the gates changed: still a new version, so every other process
            # version keeps the step's gates as they were.
            updated = instance.create_new_version(**version_kwargs)
            if validated_data:
                updated = super().update(updated, validated_data)
        else:
            updated = apply_versioned_update(
                instance, validated_data,
                non_versioning_fields=self._NON_VERSIONING_FIELDS,
                default_update=super().update,
                version_kwargs=version_kwargs,
            )
        if timing_data is not serializers.empty:
            self._write_timing(updated, timing_data)
        if gates_changed and gates is not serializers.empty:
            from Tracker.services.mes.step_gates import set_step_gates
            set_step_gates(updated, [dict(g) for g in gates])
        if tooling_changed:
            updated.required_tooling.set(tooling)
        return updated

    def create(self, validated_data):
        timing_data = validated_data.pop('timing', None)
        gates = validated_data.pop('gate_rows', None)
        tooling = validated_data.pop('required_tooling', None)
        step = super().create(validated_data)
        if tooling:
            step.required_tooling.set(tooling)
        if timing_data:
            self._write_timing(step, timing_data)
        if gates is not None:
            from Tracker.services.mes.step_gates import set_step_gates
            set_step_gates(step, [dict(g) for g in gates])
        return step

    @staticmethod
    def _write_timing(step, data):
        """Create-or-update the step's timing row.

        `null` clears it — an untimed step is a real state (the solver sizes it to zero
        and RCCP reads it as free), so it has to be expressible, not just unreachable.
        """
        if data is None:
            StepTiming.objects.filter(step=step).delete()
            return
        # `archived: False` revives a previously-cleared row: the FK is a OneToOne,
        # so a soft-deleted row still occupies the slot and a plain create would
        # collide.
        StepTiming.objects.update_or_create(
            step=step, defaults={'tenant': step.tenant, 'archived': False,
                                 'deleted_at': None, **data})

    def _resolve_editing_process(self):
        """Read `?process=<uuid>` and return the Process row if it exists
        and belongs to the caller's tenant. Silently ignores invalid /
        cross-tenant ids — the absence of a process context is not an
        error; it just means no junction flip happens.
        """
        request = self.context.get('request')
        if request is None:
            return None
        process_id = request.query_params.get('process')
        if not process_id:
            return None
        try:
            # tenant-safe: SecureManager auto-scopes by ContextVar set
            # via TenantMiddleware on the current request.
            return Processes.objects.get(id=process_id)
        except Processes.DoesNotExist:
            return None

    @extend_schema_field(_PART_TYPE_INFO_SCHEMA)
    def get_part_type_info(self, obj):
        if obj.part_type:
            return {'id': obj.part_type.id, 'name': obj.part_type.name, 'version': obj.part_type.version,
                    'ID_prefix': obj.part_type.ID_prefix}
        return None


# ===== STEP EXECUTION SERIALIZERS =====

class StepExecutionSerializer(SecureModelMixin):
    """
    Serializer for step execution tracking (workflow engine).

    Provides WIP tracking, visit history, and operator assignment info.
    """
    # Related info
    part_info = serializers.SerializerMethodField()
    step_info = serializers.SerializerMethodField()
    assigned_to_info = serializers.SerializerMethodField()
    completed_by_info = serializers.SerializerMethodField()

    # Computed fields
    duration_seconds = serializers.SerializerMethodField()
    is_active = serializers.SerializerMethodField()
    repair_result_offered = serializers.SerializerMethodField(
        help_text="Whether 'Needs repair' (REPAIR) is a result an inspector may record on "
                  "this visit: a core in rebuild at a check with planned repairs. The "
                  "server refuses it anywhere else. Set on a single execution; null in lists.")
    # Start Work's chosen production machine; the view reads it from the request and
    # records it (StepExecutionViewSet._chosen_machine). Not a model field.
    equipment = serializers.UUIDField(
        write_only=True, required=False,
        help_text="Starting it (status IN_PROGRESS): the production machine chosen at "
                  "Start Work, one the step runs on. Without it, the machine planned now.")

    def validate(self, attrs):
        attrs = super().validate(attrs)
        attrs.pop('equipment', None)
        # A visit's status moves only through its actions (start, complete, reassign…),
        # which run the gates and the routing decision. A create may open it started —
        # the Start Work funnel posts status=IN_PROGRESS, gated in the viewset — but an
        # edit can't move it.
        if (self.instance is not None and 'status' in attrs
                and attrs['status'] != self.instance.status):
            raise serializers.ValidationError(
                {'status': "A visit's status changes through its start and complete actions."})
        return attrs

    class Meta:
        model = StepExecution
        fields = (
            'id', 'part', 'step', 'visit_number',
            'part_info', 'step_info',
            'entered_at', 'exited_at', 'duration_seconds',
            'assigned_to', 'assigned_to_info',
            'completed_by', 'completed_by_info', 'undone_at', 'undone_by',
            'next_step', 'decision_result', 'status', 'is_active',
            'training_authorization', 'repair_result_offered',
            'created_at', 'updated_at', 'archived', 'equipment',
        )
        read_only_fields = (
            'created_at', 'updated_at', 'part_info', 'step_info',
            'assigned_to_info', 'completed_by_info', 'duration_seconds', 'is_active',
            # Set by a step rollback (rollback_part_step), never by an edit.
            'undone_at', 'undone_by',
            # Server-computed competence snapshot / override log — never client-set.
            'training_authorization',
            # Who holds the visit is set by its start (to whoever starts it) or by the
            # supervised reassign action, never written here.
            'assigned_to',
            # Routing: the branch a staged unit takes is decided by resolve_step_decision
            # or its QA result, never written by a client; a resume reads it.
            'next_step', 'decision_result',
        )



    @extend_schema_field(serializers.BooleanField(allow_null=True))
    def get_repair_result_offered(self, obj):
        # Per row it costs a core lookup and an edge query, so only on a single read.
        view = self.context.get('view')
        if getattr(view, 'action', None) != 'retrieve':
            return None
        from Tracker.services.reman.repair_routing import repair_result_offered
        return repair_result_offered(obj.part, obj.step)

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_part_info(self, obj):
        if obj.part:
            return {
                'id': obj.part.id,
                'ERP_id': obj.part.ERP_id,
                'status': obj.part.part_status,
                'part_type_name': obj.part.part_type.name if obj.part.part_type else None,
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_step_info(self, obj):
        if obj.step:
            # Get step order from ProcessStep using the part's work_order process context
            step_order = None
            if obj.part and obj.part.work_order and obj.part.work_order.process:
                ps = ProcessStep.objects.filter(
                    process=obj.part.work_order.process,
                    step=obj.step
                ).first()
                if ps:
                    step_order = ps.order

            return {
                'id': obj.step.id,
                'name': obj.step.name,
                'order': step_order,
                'is_decision_point': obj.step.is_decision_point,
                'decision_type': obj.step.decision_type,
                'max_visits': obj.step.max_visits,
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_assigned_to_info(self, obj):
        if obj.assigned_to:
            return {
                'id': obj.assigned_to.id,
                'username': obj.assigned_to.username,
                'full_name': obj.assigned_to.get_full_name().strip(),
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_completed_by_info(self, obj):
        if obj.completed_by:
            return {
                'id': obj.completed_by.id,
                'username': obj.completed_by.username,
                'full_name': obj.completed_by.get_full_name().strip(),
            }
        return None

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_duration_seconds(self, obj):
        """Return duration in seconds for easier JS handling."""
        duration = obj.duration
        if duration:
            return duration.total_seconds()
        return None

    @extend_schema_field(serializers.BooleanField())
    def get_is_active(self, obj):
        """Whether this execution is still active (not exited)."""
        return obj.exited_at is None


class StepExecutionCreateSerializer(StepExecutionSerializer):
    """Documentation-only view of the create body.

    POST /api/StepExecutions/ accepts three fields that are NOT on the model
    and NOT on StepExecutionSerializer: the second-person override credentials.
    `StepExecutionViewSet.create` reads them straight off `request.data`
    (`_verify_supervisor` for the email/password pair, `override_reason` for the
    log) before delegating to the normal create, so they never pass through a
    serializer.

    Undeclared, the generated client's body schema omitted them — and zod
    strips unknown keys, so a client using the typed method would have had its
    override credentials silently dropped and hit the competence gate with no
    way past it.

    Referenced only from `@extend_schema(request=...)`; never instantiated for
    validation, so it changes the contract and nothing else.
    """

    override_email = serializers.EmailField(required=False, write_only=True)
    override_password = serializers.CharField(required=False, write_only=True)
    override_reason = serializers.CharField(
        required=False, allow_blank=True, write_only=True
    )

    class Meta(StepExecutionSerializer.Meta):
        fields = StepExecutionSerializer.Meta.fields + (
            'override_email', 'override_password', 'override_reason',
        )


class InFlightItemSerializer(serializers.Serializer):
    """One open part visit or load, for the Resume / Continue work picker
    (services/mes/in_flight). Read only."""
    kind = serializers.ChoiceField(choices=['part', 'load'])
    id = serializers.UUIDField()
    step_id = serializers.UUIDField()
    step_name = serializers.CharField()
    part_id = serializers.UUIDField(allow_null=True)
    part_erp_id = serializers.CharField(allow_null=True)
    part_count = serializers.IntegerField()
    work_order_id = serializers.UUIDField(allow_null=True)
    work_order_erp_id = serializers.CharField(allow_null=True)
    status = serializers.CharField()
    sealed_at = serializers.DateTimeField(allow_null=True)
    holder_id = serializers.IntegerField(allow_null=True)
    holder_name = serializers.CharField(allow_blank=True)
    started_at = serializers.DateTimeField(allow_null=True)
    entered_at = serializers.DateTimeField(allow_null=True)
    substeps_total = serializers.IntegerField()
    substeps_done = serializers.IntegerField()
    holder_off_clock = serializers.BooleanField()
    resume_execution_id = serializers.UUIDField(allow_null=True)
    resume_part_id = serializers.UUIDField(allow_null=True)


class InFlightSerializer(serializers.Serializer):
    """Resumable work for the picker, and the count of started visits that are done on
    the holder's side and waiting on someone else (services/mes/in_flight)."""
    items = InFlightItemSerializer(many=True)
    waiting = serializers.IntegerField(help_text="All started visits done and waiting.")
    waiting_on_qa = serializers.IntegerField(help_text="…on QA buy-off / FPI, or an approval.")
    waiting_on_disposition = serializers.IntegerField(help_text="…on a disposition (quarantined).")
    waiting_on_hold = serializers.IntegerField(help_text="…on a work order hold.")
    waiting_on_lot = serializers.IntegerField(help_text="…recorded; it moves on with its lot.")


class StepExecutionListSerializer(SecureModelMixin):
    """Lightweight serializer for list views - avoids N+1 with select_related."""
    # StepExecution.part is nullable (receiving-inspection / OSP-return-inspection
    # executions have no part), so these source-through fields must allow null —
    # otherwise the zod client rejects the response the first time part is None.
    part_erp_id = serializers.CharField(source='part.ERP_id', read_only=True, allow_null=True)
    part_status = serializers.CharField(source='part.part_status', read_only=True, allow_null=True)
    # The run's work order, so Resume can open a batch step with its batch panel (it
    # needs the work order; without it the operator was stuck — walk 2026-10-22).
    work_order = serializers.CharField(source='part.work_order_id', read_only=True, allow_null=True)
    # Its number, for pickers that offer the run's work order (the operator home's
    # machine-problem dialog).
    work_order_erp_id = serializers.CharField(source='part.work_order.ERP_id', read_only=True,
                                              allow_null=True)
    step_name = serializers.CharField(source='step.name', read_only=True)
    step_order = serializers.SerializerMethodField()
    assigned_to_name = serializers.SerializerMethodField()

    class Meta:
        model = StepExecution
        fields = (
            'id', 'part', 'part_erp_id', 'part_status', 'work_order', 'work_order_erp_id',
            'step', 'step_name', 'step_order', 'visit_number',
            'entered_at', 'started_at', 'exited_at', 'status',
            'assigned_to', 'assigned_to_name', 'decision_result'
        )

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_step_order(self, obj):
        """Get step order from ProcessStep using part's work_order process context."""
        if obj.step and obj.part and obj.part.work_order and obj.part.work_order.process:
            ps = ProcessStep.objects.filter(
                process=obj.part.work_order.process,
                step=obj.step
            ).first()
            if ps:
                return ps.order
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_assigned_to_name(self, obj):
        if obj.assigned_to:
            return obj.assigned_to.get_full_name().strip()
        return None


class GateDecisionSerializer(serializers.ModelSerializer):
    """One gate's outcome for one visit: the decision log (services/mes/gates.py)."""
    decided_by_name = serializers.SerializerMethodField()

    class Meta:
        from Tracker.models import GateDecision
        model = GateDecision
        fields = ('id', 'step_execution', 'gate', 'stage', 'outcome', 'decided_by',
                  'decided_by_name', 'decided_at', 'reason', 'reference')
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_decided_by_name(self, obj):
        u = obj.decided_by
        return (u.get_full_name().strip() or u.get_username()) if u else None


class WIPSummarySerializer(serializers.Serializer):
    """Serializer for WIP summary by step."""
    step_id = serializers.UUIDField()
    step_name = serializers.CharField()
    step_order = serializers.IntegerField()
    is_decision_point = serializers.BooleanField()
    pending_count = serializers.IntegerField()
    in_progress_count = serializers.IntegerField()
    total_active = serializers.IntegerField()


class StepSerializer(_StepGateFieldsMixin, SecureModelMixin):
    """Step serializer - just the node properties (no process/order/branching)"""
    # The step's gates (StepRequirement rows); the flag names are read from them.
    gates = StepGateSerializer(many=True, read_only=True, source='gate_rows')
    part_type_name = serializers.CharField(source="part_type.name", read_only=True, allow_null=True)
    outside_supplier_name = serializers.CharField(source="outside_supplier.name", read_only=True, allow_null=True)
    # A Repair node's code, for the editor's label and picker.
    repair_code_code = serializers.CharField(source="repair_code.code", read_only=True, allow_null=True)
    repair_code_name = serializers.CharField(source="repair_code.name", read_only=True, allow_null=True)
    # The solver's setup/cycle for the step. The flow editor reads steps through this
    # serializer and it was missing, so every step read "Not set — taking no time" while
    # StepTiming held real figures (Engineering walk).
    timing = StepTimingSerializer(read_only=True, allow_null=True)

    class Meta:
        model = Steps
        fields = [
            "id", "name", "operation_number", "description", "part_type", "part_type_name", "expected_duration",
            "timing", "labor_model",
            # QA settings
            "requires_qa_signoff", "qa_signoff_assurance", "sampling_required", "min_sampling_rate",
            "block_on_quarantine", "block_on_measurement_failure", "pass_threshold",
            # Batch completion — lot moves as a unit; pass_threshold is the
            # cohort-readiness fraction (% READY before the batch advances).
            "requires_batch_completion",
            # First Piece Inspection
            "requires_first_piece_inspection", "fpi_scope",
            # Substep order for the operator: 'sequential' or 'free_order'
            "sequencing_mode",
            # Workflow engine - step type & behavior
            "step_type", "is_decision_point", "decision_type",
            # Repair node (reman)
            "repair_code", "repair_code_code", "repair_code_name",
            # Outside processing (subcontract op — Flow B)
            "is_outside_process", "outside_supplier", "outside_supplier_name",
            "outside_special_process", "outside_process_lead_days",
            # Workflow engine - terminal
            "is_terminal", "terminal_status",
            # Workflow engine - cycle control. Who may work a repeat visit
            # (ANY / SAME / DIFFERENT / ROLE + its role) — enforced at start/claim.
            "max_visits", "revisit_assignment", "revisit_role",
            # The step's gates.
            "gates",
        ]


class ProcessStepSerializer(serializers.ModelSerializer):
    """ProcessStep junction serializer - links step to process with order"""
    step = StepSerializer(read_only=True)
    step_id = serializers.UUIDField(write_only=True)

    class Meta:
        model = ProcessStep
        # The junction's other two flags were never exposed, so the editor could not
        # read or write an early-exit path or a disabled auto-advance — they were
        # settable only through the admin.
        fields = ["id", "step", "step_id", "order",
                  "is_entry_point", "is_exit_point", "auto_advance"]


class StepEdgeSerializer(SecureModelMixin):
    """StepEdge serializer - DAG edges between steps"""
    from_step_name = serializers.CharField(source="from_step.name", read_only=True)
    to_step_name = serializers.CharField(source="to_step.name", read_only=True)

    class Meta:
        model = StepEdge
        fields = [
            "id", "from_step", "to_step", "edge_type",
            "from_step_name", "to_step_name",
            "condition_measurement", "condition_operator", "condition_value",
            "max_minutes", "tech_continuity",
            # On a branch to a Repair node: the repair is pre-approved at this check.
            "pre_approved",
        ]


class PartTypesSerializer(SecureModelMixin):
    """Part types serializer with versioning support.

    Content edits (name, ID_prefix, ERP_id, ITAR fields) create a new
    version via `create_new_version`.  Archive-only updates go through a
    plain save.
    """

    # Fields whose edits should NOT trigger a new version: archiving, and the buy-side
    # planning figures — a new lead time from the supplier isn't a new revision of the
    # part (auditlog still records it).
    # The default disassembly process is the teardown picker's preselection, not part of
    # the part's definition.
    _NON_VERSIONING_FIELDS = frozenset({
        'archived', 'preferred_supplier', 'purchase_lead_time_days', 'safety_stock',
        'default_disassembly_process',
        # The cycle-count class says how often its stock is counted, not what the part is.
        'abc_class'})

    preferred_supplier_name = serializers.CharField(
        source='preferred_supplier.name', read_only=True, allow_null=True)

    class Meta:
        model = PartTypes
        fields = [
            'id', 'tenant', 'external_id', 'created_at', 'updated_at', 'archived',
            'name', 'ID_prefix', 'ERP_id',
            'requires_supplier_qualification', 'requires_part_approval',
            'can_make', 'can_buy', 'can_recover', 'purchase_lead_time_days',
            'preferred_supplier', 'preferred_supplier_name', 'safety_stock', 'abc_class',
            'purchase_unit', 'units_per_purchase_unit', 'requires_coc', 'requires_heat_number',
            'itar_controlled', 'eccn', 'usml_category',
            'default_disassembly_process',
            'version', 'is_current_version', 'previous_version',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'version',
                            'is_current_version', 'previous_version']

    def validate_default_disassembly_process(self, value):
        if value is not None and not value.is_disassembly:
            raise serializers.ValidationError(f"{value.name} isn't a disassembly process.")
        return value

    def update(self, instance, validated_data):
        """Route content edits through `create_new_version`; let
        archive toggles through as a plain save."""
        from Tracker.services.core.versioning import apply_versioned_update
        return apply_versioned_update(
            instance, validated_data,
            non_versioning_fields=self._NON_VERSIONING_FIELDS,
            default_update=super().update,
        )


class PartTypeSourcingSerializer(serializers.ModelSerializer):
    """A part type's buy-side planning figures, edited in place (no new version)."""
    preferred_supplier = TenantScopedPrimaryKeyRelatedField(
        queryset=Companies.unscoped.all(), allow_null=True, required=False)

    class Meta:
        model = PartTypes
        fields = ['preferred_supplier', 'purchase_lead_time_days', 'safety_stock', 'abc_class']

    def validate_preferred_supplier(self, value):
        if value is not None and not value.is_supplier:
            raise serializers.ValidationError(f"{value.name} isn't set up as a supplier.")
        return value


class PartTypeSerializer(serializers.ModelSerializer):
    """Legacy part type serializer"""

    class Meta:
        model = PartTypes
        fields = [
            'id', 'tenant', 'external_id', 'created_at', 'updated_at',
            'name', 'ID_prefix', 'ERP_id',
            'requires_supplier_qualification', 'requires_part_approval',
            'itar_controlled', 'eccn', 'usml_category',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class PartTypeSelectSerializer(serializers.ModelSerializer):
    """Lightweight part type serializer for dropdown/combobox selections"""

    class Meta:
        model = PartTypes
        fields = ('id', 'name', 'ID_prefix')


class ProcessesSerializer(SecureModelMixin):
    """Processes serializer with graph structure"""
    part_type_name = serializers.CharField(source="part_type.name", read_only=True, allow_null=True)
    process_steps = ProcessStepSerializer(many=True, read_only=True)
    step_edges = StepEdgeSerializer(many=True, read_only=True)
    num_steps = serializers.SerializerMethodField()

    class Meta:
        model = Processes
        fields = [
            'id', 'tenant', 'external_id', 'created_at', 'updated_at',
            'name', 'is_remanufactured', 'is_disassembly', 'part_type',
            'status', 'category', 'change_description', 'approved_at', 'approved_by',
            'default_scrap_rate',
            # A temporary change (deviation): set by change control, never by hand.
            'is_temporary', 'temporary_until',
            # Serializer-specific fields
            'part_type_name', 'process_steps', 'step_edges', 'num_steps',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'approved_at', 'approved_by',
                            'is_temporary', 'temporary_until']

    @extend_schema_field(serializers.IntegerField())
    def get_num_steps(self, obj):
        """Return the number of steps in this process."""
        return obj.process_steps.count()


class ProcessWithStepsSerializer(SecureModelMixin):
    """
    Process with steps serializer for creation/updates.

    Uses graph structure:
    - `nodes`: Step definitions (id, name, step_type, etc.)
    - `edges`: Connections between steps (from_step, to_step, edge_type)

    Frontend sends:
    {
        "name": "My Process",
        "part_type": 1,
        "nodes": [
            {"id": 1, "name": "Step 1", "order": 1, ...},  # existing step
            {"id": -1, "name": "New Step", "order": 2, ...},  # new step (negative ID)
        ],
        "edges": [
            {"from_step": 1, "to_step": -1, "edge_type": "default"},  # can reference temp IDs
        ]
    }
    """
    # Read: return nested structure
    process_steps = ProcessStepSerializer(many=True, read_only=True)
    step_edges = StepEdgeSerializer(many=True, read_only=True)

    # Write: accept nodes and edges
    nodes = serializers.ListField(child=serializers.DictField(), write_only=True, required=False)
    edges = serializers.ListField(child=serializers.DictField(), write_only=True, required=False)

    class Meta:
        model = Processes
        fields = [
            "id", "name", "is_remanufactured", "is_disassembly", "part_type",
            # Graph structure (read)
            "process_steps", "step_edges",
            # Graph structure (write)
            "nodes", "edges",
            # Approval workflow fields
            "status", "change_description", "approved_at", "approved_by",
            # Versioning
            "version", "previous_version", "is_current_version",
            # A temporary change (deviation): set by change control, never by hand.
            "is_temporary", "temporary_until",
        ]
        read_only_fields = ["approved_at", "approved_by", "version", "previous_version", "is_current_version",
                            "is_temporary", "temporary_until"]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # A node carries step fields, the sampling settings among them: the sampling
        # permission's, as on the Steps PATCH (ruling 2026-12-17).
        from rest_framework.exceptions import PermissionDenied
        from Tracker.models import Steps
        from Tracker.services.mes.steps import sampling_change_refusal
        user = getattr(self.context.get('request'), 'user', None)
        nodes = attrs.get('nodes') or []
        # A new node carries a temp id (zero or negative); an existing one its step's id.
        import uuid

        def _step_id(value):
            try:
                return str(uuid.UUID(str(value)))
            except (TypeError, ValueError, AttributeError):
                return None   # a temp id (zero or negative) — a new step

        ids = [i for i in (_step_id(n.get('id')) for n in nodes) if i]
        existing = {str(s.pk): s for s in Steps.objects.filter(pk__in=ids)}  # tenant-safe: .objects auto-scopes to the request tenant
        for node in nodes:
            refusal = sampling_change_refusal(user, existing.get(_step_id(node.get('id'))), node)
            if refusal:
                raise PermissionDenied(refusal)
        return attrs

    def create(self, validated_data):
        from Tracker.services.mes.processes import create_process_with_steps
        return create_process_with_steps(validated_data)

    def update(self, instance, validated_data):
        """
        Update process with graph structure.

        - Nodes with positive ID: UPDATE existing step
        - Nodes with negative ID: CREATE new step
        - Nodes in DB but not in payload: REMOVE from process (step may be shared)
        - Edges: Replace all (delete and recreate)
        """
        from Tracker.services.mes.processes import update_process_with_steps
        user = self.context['request'].user if 'request' in self.context else None
        try:
            return update_process_with_steps(instance, validated_data, user=user)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


# ===== EQUIPMENT SERIALIZERS =====

class EquipmentTypeSerializer(SecureModelMixin):
    """Equipment type serializer.

    EquipmentType is a versioned configuration record. Content edits
    (name, description, calibration settings, portability flags) route
    through `create_new_version`. Archiving goes through a plain save.
    """

    class Meta:
        model = EquipmentType
        fields = [
            'id', 'tenant', 'external_id', 'created_at', 'updated_at',
            'name', 'description', 'requires_calibration',
            'default_calibration_interval_days', 'is_portable', 'track_downtime',
            'archived', 'version',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'version']

    _NON_VERSIONING_FIELDS = frozenset({'archived'})

    def update(self, instance, validated_data):
        """Route content edits through `create_new_version`; let
        archive toggles through as a plain save."""
        from Tracker.services.core.versioning import apply_versioned_update
        return apply_versioned_update(
            instance, validated_data,
            non_versioning_fields=self._NON_VERSIONING_FIELDS,
            default_update=super().update,
        )


class EquipmentsSerializer(SecureModelMixin):
    """Equipment serializer.

    Equipments is a versioned asset record. Content edits (name, type,
    serial number, calibration settings, identity fields) route through
    `create_new_version`. Archiving and operational status changes go
    through a plain save.
    """
    equipment_type_name = serializers.CharField(source="equipment_type.name", read_only=True, allow_null=True)
    location_name = serializers.SerializerMethodField()
    # CURRENT / DUE_SOON / OVERDUE / FAILED, or null when the gauge isn't calibrated —
    # so a picker can say "calibration overdue" before the reading is taken.
    calibration_status = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_calibration_status(self, obj):
        return obj.calibration_status

    # When the latest calibration falls due, so a picker can say "calibration overdue
    # since <date>". Null when never calibrated.
    next_calibration_due = serializers.DateField(read_only=True, allow_null=True)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_location_name(self, obj):
        return obj.location.name if obj.location_id else None

    requires_calibration = serializers.BooleanField(read_only=True)
    calibration_interval_effective = serializers.SerializerMethodField(
        help_text="Days between calibrations: the gauge's own interval, else its type's.")
    # Per-item overrides of the type's calibration defaults, and the machine's own
    # operating shifts (user decision 2026-10-29: these had no control anywhere).
    # Null override = follow the type.
    requires_calibration_override = serializers.BooleanField(
        source='_requires_calibration_override', allow_null=True, required=False,
        help_text="Overrides the type's Requires calibration for this item; null follows the type.")
    operating_shifts = TenantScopedPrimaryKeyRelatedField(
        queryset=Shift.unscoped.all(), many=True, required=False,
        help_text="Shifts this machine runs; empty follows the plant's shift calendar.")

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_calibration_interval_effective(self, obj):
        return obj.get_effective_calibration_interval()

    class Meta:
        model = Equipments
        fields = [
            "id", "name", "equipment_type", "equipment_type_name",
            "serial_number", "manufacturer", "model_number", "location", "location_name", "status",
            "calibration_status", "next_calibration_due", "requires_calibration",
            "calibration_interval_effective", "calibration_interval_days", "requires_calibration_override", "operating_shifts",
            "is_schedulable", "runs_unattended", "batch_capacity", "batch_mode", "notes",
            "created_at", "updated_at", "archived", "version",
        ]
        read_only_fields = ("created_at", "updated_at", "version")

    # status, is_schedulable, runs_unattended, batch_capacity/mode are operational/
    # scheduling states (calibration/maintenance, scheduling toggles, batch load), not
    # config content — a plain save, not a new version.
    _NON_VERSIONING_FIELDS = frozenset(
        {'archived', 'status', 'is_schedulable', 'runs_unattended', 'batch_capacity', 'batch_mode'})
    # Operating shifts are a scheduling calendar (M2M), written onto whichever row the
    # update returns — a version fork returns a new one.

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance is not None and 'status' in attrs:
            from Tracker.services.mes.equipment import check_status_change
            try:
                check_status_change(self.instance, attrs['status'])
            except ValueError as e:
                raise serializers.ValidationError({'status': str(e)})
        # A machine is placed at a live, active location, as stock is (locations.location_refusal).
        new_loc = attrs.get('location')
        if new_loc is not None and new_loc.pk != getattr(self.instance, 'location_id', None):
            from Tracker.services.mes.locations import location_refusal
            refusal = location_refusal(new_loc)
            if refusal:
                raise serializers.ValidationError({'location': refusal})
        return attrs

    def update(self, instance, validated_data):
        """Route content edits through `create_new_version`; let
        archive and status changes through as a plain save."""
        from Tracker.services.core.versioning import apply_versioned_update
        shifts = validated_data.pop('operating_shifts', None)
        updated = apply_versioned_update(
            instance, validated_data,
            non_versioning_fields=self._NON_VERSIONING_FIELDS,
            default_update=super().update,
        )
        if shifts is not None:
            updated.operating_shifts.set(shifts)
        return updated


class EquipmentSerializer(SecureModelMixin):
    """Legacy equipment serializer"""
    equipment_type_name = serializers.CharField(source="equipment_type.name", read_only=True, allow_null=True)
    location_name = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_location_name(self, obj):
        return obj.location.name if obj.location_id else None

    class Meta:
        model = Equipments
        fields = [
            "id", "name", "equipment_type", "equipment_type_name",
            "serial_number", "manufacturer", "model_number", "location", "location_name", "status", "notes",
            "created_at", "updated_at", "archived"
        ]
        read_only_fields = ("created_at", "updated_at")


class EquipmentSelectSerializer(serializers.ModelSerializer):
    """Equipment select serializer"""
    equipment_type = EquipmentTypeSerializer(read_only=True)
    location = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_location(self, obj):
        return obj.location.name if obj.location_id else None

    class Meta:
        model = Equipments
        fields = [
            'id', 'name', 'serial_number', 'equipment_type',
            'status', 'location', 'manufacturer', 'model_number',
        ]


# Note: ExternalAPIOrderIdentifier serializer moved to integrations/hubspot_serializers.py


# ===== MILESTONE SERIALIZERS =====

class MilestoneSerializer(SecureModelMixin):
    """Single milestone within a template."""
    display_name = serializers.SerializerMethodField()

    class Meta:
        model = Milestone
        fields = [
            'id', 'template', 'name', 'customer_display_name', 'display_name',
            'display_order', 'description', 'is_active',
        ]
        read_only_fields = ['id', 'display_name']

    @extend_schema_field(serializers.CharField())
    def get_display_name(self, obj):
        return obj.get_display_name()


class MilestoneTemplateSerializer(SecureModelMixin):
    """Milestone template with nested milestones."""
    milestones = MilestoneSerializer(many=True, read_only=True)
    # Why this revision exists. Write-only and optional: a rename without one is
    # recorded with a stock note rather than refused, as every edit used to be.
    change_description = serializers.CharField(
        write_only=True, required=False, allow_blank=True,
        help_text="Reason for this revision, recorded on the new version.")

    class Meta:
        model = MilestoneTemplate
        fields = [
            'id', 'name', 'description', 'is_default', 'milestones',
            'created_at', 'updated_at', 'archived', 'version', 'change_description',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'version']

    # Fields whose edits are metadata/soft-delete only and should NOT
    # trigger a new version. `is_default` says which template new orders get, not
    # what the template is.
    _NON_VERSIONING_FIELDS = frozenset({'archived', 'is_default'})

    def create(self, validated_data):
        validated_data.pop('change_description', None)  # a first version has nothing to explain
        return super().create(validated_data)

    def update(self, instance, validated_data):
        """Route content edits through `create_new_version`; let
        archive toggles through as a plain save."""
        from Tracker.services.core.versioning import apply_versioned_update
        note = (validated_data.pop('change_description', None) or '').strip()
        return apply_versioned_update(
            instance, validated_data,
            non_versioning_fields=self._NON_VERSIONING_FIELDS,
            default_update=super().update,
            version_kwargs={'change_description': note or 'Edited from the milestones page'},
        )


class MilestoneTemplateListSerializer(SecureModelMixin):
    """Lightweight template serializer for list views (no nested milestones)."""
    milestone_count = serializers.SerializerMethodField()

    class Meta:
        model = MilestoneTemplate
        fields = ['id', 'name', 'description', 'is_default', 'milestone_count']

    @extend_schema_field(serializers.IntegerField())
    def get_milestone_count(self, obj):
        return obj.milestones.count()


# ===== BULK OPERATION SERIALIZERS =====

class BulkAddPartsSerializer(serializers.Serializer):
    """Legacy bulk add parts serializer"""
    part_type = TenantScopedPrimaryKeyRelatedField(queryset=PartTypes.unscoped.all(), source="part_type_id")
    step = TenantScopedPrimaryKeyRelatedField(queryset=Steps.unscoped.all(), source="step_id")
    quantity = serializers.IntegerField(min_value=1)
    part_status = serializers.ChoiceField(choices=PartsStatus.choices)
    process_id = serializers.UUIDField()
    ERP_id = serializers.CharField()


class BulkRemovePartsSerializer(serializers.Serializer):
    """Legacy bulk remove parts serializer"""
    ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)


# ===== STEP ADVANCEMENT SERIALIZERS =====

class StepAdvancementSerializer(serializers.ModelSerializer):
    """Serializer for part step advancement"""

    class Meta:
        model = Parts
        fields = ['id', 'part_status', 'step']
        read_only_fields = ['id', 'part_status', 'step']

    def update(self, instance, validated_data):
        """Use model method for step advancement"""
        result = instance.increment_step()
        return instance


class IncrementStepSerializer(serializers.ModelSerializer):
    """Legacy increment step serializer"""

    class Meta:
        model = Parts
        fields = []

    def update(self, instance, validated_data):
        result = instance.increment_step()
        return instance


class BulkStepAdvancementSerializer(serializers.Serializer):
    """Serializer for bulk step advancement"""
    step_id = serializers.UUIDField()

    def advance_parts_at_step(self, order):
        """Use model method for bulk step advancement"""
        step_id = self.validated_data['step_id']
        return order.bulk_increment_parts_at_step(step_id)


# ===== CSV UPLOAD SERIALIZERS =====

class WorkOrderCSVUploadSerializer(serializers.Serializer):
    """Serializer for CSV work order uploads using model methods"""
    ERP_id = serializers.CharField()
    workorder_status = serializers.ChoiceField(choices=WorkOrderStatus.choices, required=False)
    related_order_erp_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    quantity = serializers.IntegerField()
    expected_completion = serializers.CharField(required=False, allow_blank=True)
    expected_duration = serializers.DurationField(required=False)
    true_duration = serializers.DurationField(required=False)
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    def validate_expected_completion(self, value):
        """Use model method for date processing"""
        if not value:
            return None
        try:
            return WorkOrder.process_csv_date(value)
        except ValueError as e:
            raise serializers.ValidationError(str(e))

    def create_work_order(self):
        """Use model method for CSV creation"""
        user = self.context.get('request', {}).user
        work_order, created, warnings = WorkOrder.create_from_csv_row(self.validated_data, user=user)
        return work_order, created, warnings


class WorkOrderUploadSerializer(serializers.Serializer):
    """Alternative work order upload serializer"""
    ERP_id = serializers.CharField()
    workorder_status = serializers.ChoiceField(choices=WorkOrderStatus.choices, required=False)
    related_order_erp_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    quantity = serializers.IntegerField()
    expected_completion = serializers.CharField(required=False, allow_blank=True)
    expected_duration = serializers.DurationField(required=False)
    true_duration = serializers.DurationField(required=False)
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    part_type_erp_id = serializers.CharField(required=False)

    def validate_expected_completion(self, value):
        """Use model method for date processing"""
        if not value:
            return None
        try:
            return WorkOrder.process_csv_date(value)
        except ValueError as e:
            raise serializers.ValidationError(str(e))

    def validate_related_order_erp_id(self, value):
        if not value:
            return None
        user = self.context['request'].user
        try:
            return Orders.objects.for_user(user).get(ERP_id=value)
        except Orders.DoesNotExist:
            return None

    def create_or_update(self, validated_data):
        """Use model method for CSV creation"""
        try:
            work_order, created, warnings = WorkOrder.create_from_csv_row(validated_data,
                                                                          user=self.context.get('request', {}).get(
                                                                              'user'))
            return work_order
        except ValueError as e:
            raise serializers.ValidationError(str(e))


class ReadyToShipPartSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    erp_id = serializers.CharField(allow_blank=True)
    work_order = serializers.UUIDField(allow_null=True)
    status = serializers.CharField()


class ReadyToShipGroupSerializer(serializers.Serializer):
    """One dispatchable group on the shipper board: parts staged at an outside-process
    step (the dispatch unit), across work orders. See outside_process.build_ready_to_ship_groups."""
    step_id = serializers.UUIDField()
    step_name = serializers.CharField()
    supplier_id = serializers.UUIDField(allow_null=True)
    supplier_name = serializers.CharField(allow_null=True)
    ready_count = serializers.IntegerField()
    parts = ReadyToShipPartSerializer(many=True)


class OutsideProcessShipmentSerializer(SecureModelMixin):
    """Outside-process (subcontract) shipment — the Flow B send/return aggregate.

    Read-mostly: shipments are created + transitioned via the viewset's send_out /
    receive_back / accept / reject actions (services.mes.outside_process), not via
    plain CRUD writes. `quantity` (the linked-part count) is the return-inspection
    lot size."""

    supplier = TenantScopedPrimaryKeyRelatedField(queryset=Companies.unscoped.all())
    step = TenantScopedPrimaryKeyRelatedField(queryset=Steps.unscoped.all())
    supplier_name = serializers.CharField(source='supplier.name', read_only=True)
    step_name = serializers.CharField(source='step.name', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    quantity = serializers.IntegerField(read_only=True)

    class Meta:
        model = OutsideProcessShipment
        fields = (
            'id', 'shipment_number', 'supplier', 'supplier_name', 'step', 'step_name',
            'work_order', 'reference', 'shipped_at', 'shipped_by',
            'return_reference', 'returned_at', 'returned_by',
            'status', 'status_display', 'quantity', 'notes',
            'created_at', 'updated_at', 'archived',
        )
        read_only_fields = (
            'shipment_number', 'shipped_at', 'shipped_by', 'returned_at', 'returned_by',
            'status', 'created_at', 'updated_at',
            'supplier_name', 'step_name', 'status_display', 'quantity',
            # The record of parts away at a vendor: removed only by DELETE, which refuses
            # while parts are still out.
            'archived',
        )


class PartHistoryChangeSerializer(serializers.Serializer):
    field = serializers.CharField()
    old = serializers.CharField(allow_null=True)
    new = serializers.CharField(allow_null=True)


class PartHistoryEntrySerializer(serializers.Serializer):
    """One audit-log entry about a serial or a record about it (services/mes/part_history)."""
    id = serializers.IntegerField()
    timestamp = serializers.DateTimeField()
    action = serializers.CharField(help_text="created / updated / deleted")
    actor_id = serializers.IntegerField(allow_null=True)
    actor_name = serializers.CharField(help_text='Empty when the system made the change.')
    record_type = serializers.CharField()
    record_id = serializers.CharField()
    record = serializers.CharField()
    changes = PartHistoryChangeSerializer(many=True)


class PartHistoryPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    results = PartHistoryEntrySerializer(many=True)
