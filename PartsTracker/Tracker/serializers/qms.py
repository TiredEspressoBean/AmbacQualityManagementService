# serializers/qms.py - Quality Management System serializers
import logging
from decimal import Decimal

from drf_spectacular.utils import extend_schema_field, inline_serializer
from rest_framework import serializers

from Tracker.models.qms import CAPA_DECISION_CHOICES
from Tracker.models import (
    # QMS models
    QualityErrorsList, MeasurementResult, QualityReports,
    QualityReportEquipment, QualityReportPersonnel, EquipmentRole, Equipments,
    QuarantineDisposition, NCR, SupplierQualification, PartApproval, User,
    # CAPA models
    CAPA, CapaTasks, CapaTaskAssignee, RcaRecord, FiveWhys, Fishbone, RootCause, CapaVerification,
    # CAPA enums
    CapaType, CapaSeverity, CapaStatus, CapaTaskType, CapaTaskStatus,
    RcaMethod, RootCauseCategory, EffectivenessResult,
    # MES Lite models
    MeasurementDefinition, Steps, WorkOrder,
    # MES Standard models
    SamplingRule, SamplingRuleSet, SamplingRuleType, SamplingAnalytics,
    SamplingAuditLog, SamplingSeverityState, SamplingTriggerState,
    # Manufacturing / supplier
    PartTypes, Companies, Parts,
    # Core models
    NotificationTask,
)

from .core import SecureModelMixin, UserSelectSerializer
from .fields import TenantScopedPrimaryKeyRelatedField

logger = logging.getLogger(__name__)


# ===== QUALITY AND ERROR SERIALIZERS =====

class QualityErrorsListSerializer(SecureModelMixin):
    """Quality errors list serializer.

    QualityErrorsList is a versioned defect-catalog entry. Any content edit
    (name, example text, part-type link, annotation flag) routes through
    `create_new_version` so changes are auditable. Archiving goes through
    a plain save because it is a soft-delete, not a content change.
    """
    # `part_type` FK is nullable on the model (tenant-wide error types are
    # part-type-agnostic), so the derived `part_type_name` must allow null
    # or zodios rejects the response on the frontend.
    part_type_name = serializers.CharField(source="part_type.name", read_only=True, allow_null=True)

    class Meta:
        model = QualityErrorsList
        fields = ["id", "error_name", "error_example", "part_type", "part_type_name",
                  "requires_3d_annotation", "archived", "version"]
        read_only_fields = ("version",)

    _NON_VERSIONING_FIELDS = frozenset({'archived'})

    def update(self, instance, validated_data):
        from Tracker.services.core.versioning import apply_versioned_update
        return apply_versioned_update(
            instance, validated_data,
            non_versioning_fields=self._NON_VERSIONING_FIELDS,
            default_update=super().update,
        )


class ErrorTypeSerializer(SecureModelMixin):
    """Legacy error type serializer"""
    part_type_name = serializers.CharField(source="part_type.name", read_only=True, allow_null=True)

    class Meta:
        model = QualityErrorsList
        fields = ["id", "error_name", "error_example", "part_type", "part_type_name", "requires_3d_annotation", "archived"]


# ===== MEASUREMENT SERIALIZERS =====

class MeasurementDefinitionSerializer(SecureModelMixin):
    """Measurement definition serializer with versioning support.

    Content edits (label, type, unit, nominal, tolerances, spc_enabled) create a
    new version via `create_new_version`.

    `required` is not exposed (user decision 2026-10-29): nothing reads it — whether a
    value must be captured is the work instruction's required node. The column stays.
    Archive-only updates go through a plain save.
    """
    step_name = serializers.SerializerMethodField()
    default_equipment_name = serializers.CharField(
        source="default_equipment.name", read_only=True, allow_null=True)
    default_equipment_status = serializers.CharField(
        source="default_equipment.status", read_only=True, allow_null=True)
    backup_equipment_name = serializers.CharField(
        source="backup_equipment.name", read_only=True, allow_null=True)
    backup_equipment_status = serializers.CharField(
        source="backup_equipment.status", read_only=True, allow_null=True)

    # Fields whose edits are soft-delete / metadata only and should NOT
    # trigger a new version.
    _NON_VERSIONING_FIELDS = frozenset({'archived'})

    class Meta:
        model = MeasurementDefinition
        fields = [
            "id", "label", "step_name", "unit", "nominal",
            "upper_tol", "lower_tol", "type", "step",
            "spc_enabled", "archived", "characteristic_number",
            "default_equipment", "default_equipment_name", "default_equipment_status",
            "backup_equipment", "backup_equipment_name", "backup_equipment_status",
            "version", "is_current_version", "previous_version",
        ]
        # `step` is writable on create (a measurement must be attached to a
        # step) but the form always sends the owning step, so versioned
        # updates carry it forward unchanged.
        read_only_fields = ["id", "version", "is_current_version",
                            "previous_version"]

    @extend_schema_field(serializers.CharField())
    def get_step_name(self, obj) -> str | None:
        return obj.step.name if obj.step else None

    def update(self, instance, validated_data):
        """Route content edits through `create_new_version`; let
        archive toggles through as a plain save."""
        from Tracker.services.core.versioning import apply_versioned_update
        return apply_versioned_update(
            instance, validated_data,
            non_versioning_fields=self._NON_VERSIONING_FIELDS,
            default_update=super().update,
        )


class MeasurementResultSerializer(SecureModelMixin):
    report = serializers.CharField(read_only=True)
    is_within_spec = serializers.BooleanField(read_only=True)
    created_by = serializers.IntegerField(read_only=True, source='created_by_id')
    # Who recorded it, by name, for the report's measurements table (B11, 2026-10-28).
    created_by_name = serializers.SerializerMethodField()
    # Denormalised spec context so a QR view can render a full measurement row
    # (label, unit, nominal ± tol) without a second round-trip per definition.
    definition_info = serializers.SerializerMethodField()
    sample_number = serializers.IntegerField(read_only=True, allow_null=True)
    created_at = serializers.DateTimeField(read_only=True)

    class Meta:
        model = MeasurementResult
        fields = ["id", "report", "definition", "definition_info", "value_numeric",
                  "value_pass_fail", "is_within_spec", "sample_number",
                  "created_by", "created_by_name", "created_at", "archived"]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_created_by_name(self, obj):
        return obj.created_by.display_name if obj.created_by_id else None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_definition_info(self, obj):
        d = obj.definition
        if not d:
            return None
        return {
            "id": d.id,
            "label": d.label,
            "type": d.type,
            "unit": d.unit,
            "nominal": str(d.nominal) if d.nominal is not None else None,
            "upper_tol": str(d.upper_tol) if d.upper_tol is not None else None,
            "lower_tol": str(d.lower_tol) if d.lower_tol is not None else None,
        }


# ===== QUALITY REPORTS SERIALIZERS =====

class QualityReportEquipmentSerializer(SecureModelMixin):
    """Nested row of (equipment, role) on a QualityReports record."""

    equipment_name = serializers.CharField(source='equipment.name', read_only=True)

    class Meta:
        model = QualityReportEquipment
        fields = ['id', 'equipment', 'equipment_name', 'role', 'notes']


class QualityReportPersonnelSerializer(serializers.ModelSerializer):
    """Nested row of (user, role, signed_at) on a QualityReports record."""

    username = serializers.CharField(source='user.username', read_only=True)
    full_name = serializers.SerializerMethodField()

    class Meta:
        model = QualityReportPersonnel
        fields = ['id', 'user', 'username', 'full_name', 'role', 'signed_at', 'notes']

    @extend_schema_field(serializers.CharField())
    def get_full_name(self, obj) -> str:
        return obj.user.get_full_name().strip() or obj.user.username


class CapaDecisionRequestSerializer(serializers.Serializer):
    """A person's call on a failed report: no CAPA needed, or put off — and why."""
    decision = serializers.ChoiceField(choices=[('NOT_REQUIRED', 'No CAPA needed'), ('DEFERRED', 'Deferred')])
    note = serializers.CharField(help_text="Why — required; it's what an auditor reads.")


def _user_info(u) -> dict:
    """The {id, username, full_name} shape the report's person fields read as."""
    return {'id': u.id, 'username': u.username, 'full_name': u.get_full_name().strip() or u.username}


class DefectRowSerializer(serializers.Serializer):
    """One defect found on an inspection record (QualityReportDefect)."""
    error_type = TenantScopedPrimaryKeyRelatedField(queryset=QualityErrorsList.unscoped.all())
    count = serializers.IntegerField(min_value=1, default=1)
    location = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    severity = serializers.ChoiceField(choices=['MINOR', 'MAJOR', 'CRITICAL'], default='MAJOR')
    notes = serializers.CharField(required=False, allow_blank=True, default='')


class QualityReportsSerializer(SecureModelMixin):
    """Quality reports serializer"""
    measurements = MeasurementResultSerializer(many=True, required=False)
    # The defects found, written with the record (services/qms/quality_report.record_defects):
    # on create, or on edit while it's still pending — a recorded result is locked.
    defect_rows = DefectRowSerializer(many=True, required=False, write_only=True)
    # Role-tagged equipment (read). The operator-runtime path populates these
    # via dedicated capture endpoints; the manual QR form writes the single
    # production machine through `production_equipment` below.
    equipment_links = QualityReportEquipmentSerializer(many=True, read_only=True)
    personnel_links = QualityReportPersonnelSerializer(many=True, read_only=True)
    # Write-only convenience for the manual QR form: the single production
    # machine, persisted as a PRODUCTION QualityReportEquipment row. Read it
    # back via `machine_info`.
    production_equipment = TenantScopedPrimaryKeyRelatedField(
        queryset=Equipments.unscoped.all(),
        required=False, allow_null=True, write_only=True,
    )

    # Display fields for related models
    part_info = serializers.SerializerMethodField()
    part_display = serializers.SerializerMethodField()
    step_info = serializers.SerializerMethodField()
    machine_info = serializers.SerializerMethodField()
    operators_info = serializers.SerializerMethodField()
    errors_info = serializers.SerializerMethodField()
    file_info = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    detected_by_info = serializers.SerializerMethodField()
    verified_by_info = serializers.SerializerMethodField()
    # The NCR this failure is on, and whether that needed a CAPA
    # (services/qms/capa_decision.py). Read-only here: recorded through the
    # `capa-decision` action, or stamped by a CAPA.
    ncr_number = serializers.CharField(source='ncr.ncr_number', read_only=True, allow_null=True)
    capa_decision = serializers.ChoiceField(source='ncr.capa_decision', choices=CAPA_DECISION_CHOICES,
                                            read_only=True, allow_null=True)
    capa_decision_note = serializers.CharField(source='ncr.capa_decision_note', read_only=True, allow_null=True)
    capa_decided_by = serializers.PrimaryKeyRelatedField(source='ncr.capa_decided_by', read_only=True, allow_null=True)
    capa_decided_at = serializers.DateTimeField(source='ncr.capa_decided_at', read_only=True, allow_null=True)
    capa_decided_by_name = serializers.SerializerMethodField()

    class Meta:
        model = QualityReports
        fields = ["id", "report_number", "step", "part", "production_equipment", "operators", "sampling_method", "status",
                  "status_display", "description", "file", "created_at", "errors", "measurements", "sampling_audit_log",
                  "detected_by", "detected_by_info", "verified_by", "verified_by_info",
                  "is_first_piece",  # First Piece Inspection flag
                  "material_lot", "osp_shipment", "sample_size", "accept_number", "reject_number",  # Receiving / OSP inspection
                  "step_execution", "substep", "batch_execution",  # Inspection-event provenance (which visit/batch, which substep)
                  "equipment_links", "personnel_links",  # New role-tagged shape
                  "part_info", "part_display", "step_info", "machine_info", "operators_info", "errors_info", "file_info", "archived",
                  "ncr", "ncr_number", "defect_rows",
                  "capa_decision", "capa_decision_note", "capa_decided_by", "capa_decided_by_name", "capa_decided_at",
                  # Withdrawn by a voided capture: kept as recorded, replaced by a new report.
                  "superseded_at", "superseded_by", "superseded_reason", "replaced_by"]
        # Provenance is written by the capture services (inline_capture /
        # operator_capture), never by an API client hand-filing a report. The NCR is
        # services/qms/ncr.py's to set.
        read_only_fields = ("report_number", "created_at",
                            "material_lot", "osp_shipment", "sample_size", "accept_number", "reject_number",
                            "step_execution", "substep", "batch_execution", "ncr",
                            "superseded_at", "superseded_by", "superseded_reason", "replaced_by")
        # DRF builds UniqueTogetherValidators for the two conditional
        # (execution, substep) constraints because these read-only nullable fields
        # default to None, then on PATCH it reads the condition field superseded_at
        # from attrs, where it isn't: KeyError. Every field in those constraints is
        # read-only here, so this serializer can't violate them; the DB enforces them.
        validators = []

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_capa_decided_by_name(self, obj):
        u = obj.ncr.capa_decided_by if obj.ncr_id else None
        return ((u.get_full_name() or "").strip() or u.email) if u is not None else None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_part_info(self, obj):
        if obj.part:
            return {
                'id': obj.part.id,
                'erp_id': obj.part.ERP_id,
                'status': obj.part.part_status,
                'part_type_name': obj.part.part_type.name if obj.part.part_type else None,
            }
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_part_display(self, obj):
        """Return a friendly part identifier: ERP ID and part type name."""
        if obj.part:
            part_type = obj.part.part_type.name if obj.part.part_type else None
            if part_type:
                return f"{obj.part.ERP_id} ({part_type})"
            return obj.part.ERP_id
        # A receiving report is about a lot, not a part — name the lot.
        if obj.material_lot_id:
            return f"Lot {obj.material_lot.lot_number}"
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_step_info(self, obj):
        if obj.step:
            # Get process name from part's work_order
            process_name = None
            if obj.part and obj.part.work_order and obj.part.work_order.process:
                process_name = obj.part.work_order.process.name
            return {
                'id': obj.step.id,
                'name': obj.step.name,
                'process_name': process_name,
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_machine_info(self, obj):
        machine = obj.primary_machine  # PRODUCTION-role equipment (QRE)
        if machine:
            return {
                'id': machine.id,
                'name': machine.name,
                'type': machine.equipment_type.name if machine.equipment_type else None,
            }
        return None

    @extend_schema_field(serializers.ListField())
    def get_operators_info(self, obj):
        # Who was on the job: the OPERATOR roles (what capture records) and the
        # deprecated `operators` M2M, once each.
        return [_user_info(op) for op in obj.operator_list]

    @extend_schema_field(serializers.ListField())
    def get_errors_info(self, obj):
        return [
            {
                'id': err.id,
                'name': err.error_name,
            }
            for err in obj.errors.all()
        ]

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_file_info(self, obj):
        if obj.file:
            return {
                'id': obj.file.id,
                'file_name': obj.file.file_name,
                'classification': obj.file.classification,
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_detected_by_info(self, obj):
        # The detector role, else the column, else the inspector (QualityReports.primary_detector).
        u = obj.primary_detector
        return _user_info(u) if u else None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_verified_by_info(self, obj):
        # A signed second signature is a VERIFIED_BY role; the column is its older form.
        u = obj.primary_verifier
        return _user_info(u) if u else None

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get('status') == 'REPAIR':
            # Offered only at a rebuild check with planned repairs, as in the runtime.
            from Tracker.services.reman.repair_routing import repair_result_refusal
            inst = self.instance
            why = repair_result_refusal(attrs.get('part', inst.part if inst else None),
                                        attrs.get('step', inst.step if inst else None))
            if why:
                raise serializers.ValidationError({'status': why})
        return attrs

    def create(self, validated_data):
        from Tracker.services.qms.quality_report import record_quality_report_side_effects

        measurements_data = validated_data.pop("measurements", [])
        production_equipment = validated_data.pop("production_equipment", None)
        defect_rows = validated_data.pop("defect_rows", [])
        report = super().create(validated_data)

        self._set_production_equipment(report, production_equipment)
        # The form writes the person columns; the role record follows them.
        from Tracker.services.qms.quality_report import sync_personnel
        sync_personnel(report)

        for m in measurements_data:
            MeasurementResult.objects.create(report=report, definition_id=m['definition'].id,
                                             value_numeric=m.get('value_numeric'),
                                             value_pass_fail=m.get('value_pass_fail'),
                                             created_by=self.context["request"].user)

        record_quality_report_side_effects(report)
        if defect_rows:
            from Tracker.services.qms.quality_report import record_defects
            record_defects(report, defect_rows)
        return report

    def update(self, instance, validated_data):
        # `production_equipment` isn't a model field; handle it, then let the
        # default update apply the rest.
        has_equipment = "production_equipment" in validated_data
        production_equipment = validated_data.pop("production_equipment", None)
        # Measurements originate from the DWI inline-capture path (Tier 2 writes
        # via services/qms/inline_capture.py), NOT the manual QR edit form.
        # Silently discard the field on update so the form can't clobber the
        # linked MeasurementResult rows by sending an empty array.
        validated_data.pop("measurements", None)
        # A recorded result isn't editable at all (approval_lock): defects come with
        # the record, or while it's pending.
        defect_rows = validated_data.pop("defect_rows", None)
        prior_status = instance.status
        people_changed = bool({"detected_by", "verified_by"} & set(validated_data))
        instance = super().update(instance, validated_data)
        if has_equipment:
            self._set_production_equipment(instance, production_equipment)
        if people_changed:
            from Tracker.services.qms.quality_report import sync_personnel
            sync_personnel(instance)
        # Edited to a result: its effects follow on the transition, as for a report
        # created at it (an edit to FAIL: the save above opened the disposition).
        from Tracker.services.qms.quality_report import on_report_resolved
        on_report_resolved(instance, prior_status)
        if defect_rows:
            from Tracker.services.qms.quality_report import record_defects
            record_defects(instance, defect_rows)
        return instance

    def _set_production_equipment(self, report, equipment):
        """Persist the manual form's single production machine as the report's
        PRODUCTION QualityReportEquipment row. None clears it."""
        report.equipment_links.filter(role=EquipmentRole.PRODUCTION).delete()
        if equipment is not None:
            QualityReportEquipment.objects.create(
                quality_report=report, equipment=equipment, role=EquipmentRole.PRODUCTION,
            )


# ===== SAMPLING RULE SERIALIZERS =====

class SamplingRuleSerializer(SecureModelMixin):
    """Enhanced sampling rule serializer"""
    rule_type_display = serializers.CharField(source='get_rule_type_display', read_only=True)
    ruleset_info = serializers.SerializerMethodField()

    # Legacy compatibility fields
    ruletype_name = serializers.SerializerMethodField()
    ruleset_name = serializers.CharField(source="ruleset.name", read_only=True)

    class Meta:
        model = SamplingRule
        fields = (
        'id', 'rule_type', 'rule_type_display', 'value', 'order', 'algorithm_description', 'last_validated', 'ruleset',
        'ruleset_info', 'created_by', 'created_at', 'modified_by', 'updated_at', 'ruletype_name',
        'ruleset_name', 'archived')
        read_only_fields = ('created_at', 'updated_at', 'ruleset_info', 'ruletype_name', 'ruleset_name')

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_ruleset_info(self, obj):
        if obj.ruleset:
            return {'id': obj.ruleset.id, 'name': obj.ruleset.name, 'version': obj.ruleset.version}
        return None

    @extend_schema_field(serializers.CharField())
    def get_ruletype_name(self, obj) -> str:
        return obj.get_rule_type_display()


# ===== SAMPLING RULESET SERIALIZERS =====

class SamplingSeverityStateSerializer(SecureModelMixin):
    """Read-only runtime Z1.4 severity state, with the switching-procedure
    position spelled out so the inspector-facing badge ("Tightened since X ·
    N more accepts returns to Normal") derives from the engine's own
    thresholds. Mutations belong exclusively to the switching engine."""
    step_name = serializers.CharField(source="step.name", read_only=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True, allow_null=True)
    rejects_in_window = serializers.SerializerMethodField()
    next_severity_on_accepts = serializers.SerializerMethodField()
    accepts_needed = serializers.SerializerMethodField()

    class Meta:
        model = SamplingSeverityState
        fields = (
            'id', 'step', 'step_name', 'supplier', 'supplier_name',
            'severity', 'severity_since', 'discontinued',
            'consecutive_accepts', 'lots_in_regime', 'rejects_in_regime',
            'rejects_in_window', 'next_severity_on_accepts', 'accepts_needed',
            'updated_at',
        )
        read_only_fields = fields

    def _status(self, obj) -> dict:
        from Tracker.services.qms.severity_switching import switching_status
        return switching_status(obj)

    @extend_schema_field(serializers.IntegerField())
    def get_rejects_in_window(self, obj) -> int:
        return self._status(obj)["rejects_in_window"]

    @extend_schema_field(serializers.CharField())
    def get_next_severity_on_accepts(self, obj) -> str:
        return self._status(obj)["next_severity_on_accepts"]

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_accepts_needed(self, obj):
        return self._status(obj)["accepts_needed"]


class SamplingRuleSetSerializer(SecureModelMixin):
    """Enhanced sampling ruleset serializer"""
    rules = serializers.SerializerMethodField()
    part_type_info = serializers.SerializerMethodField()
    process_info = serializers.SerializerMethodField()
    step_info = serializers.SerializerMethodField()

    # Legacy compatibility fields
    part_type_name = serializers.CharField(source="part_type.name", read_only=True)
    process_name = serializers.CharField(source="process.name", read_only=True)

    class Meta:
        model = SamplingRuleSet
        fields = ('id', 'name', 'origin', 'active', 'version', 'is_fallback', 'fallback_duration',
                  'part_type', 'part_type_info', 'process', 'process_info', 'step', 'step_info', 'rules',
                  'supplier', 'aql', 'inspection_level', 'severity', 'strategy',  # acceptance sampling
                  'gate_metric', 'gate_threshold', 'gate_window', 'gate_window_n', 'gate_min_sample',  # quality gate
                  'gate_actions', 'gate_capa_type', 'gate_capa_severity', 'gate_approval_template',
                  'created_by', 'created_at', 'modified_by', 'updated_at', 'part_type_name', 'process_name', 'archived')
        read_only_fields = (
            'created_at', 'updated_at', 'rules', 'part_type_info', 'process_info', 'step_info',
            'part_type_name', 'process_name', 'version')

    def validate(self, attrs):
        from Tracker.services.qms.acceptance_sampling import aql_refusal
        strategy = attrs.get('strategy', getattr(self.instance, 'strategy', ''))
        aql = attrs.get('aql', getattr(self.instance, 'aql', None))
        refusal = aql_refusal(strategy, aql)
        if refusal:
            raise serializers.ValidationError({'aql': refusal})
        return super().validate(attrs)

    @extend_schema_field(serializers.ListField())
    def get_rules(self, obj):
        return obj.get_rules_summary() if hasattr(obj, 'get_rules_summary') else list(
            obj.rules.all().values('id', 'rule_type', 'value', 'order', 'algorithm_description', 'last_validated'))

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_part_type_info(self, obj):
        if obj.part_type:
            return {'id': obj.part_type.id, 'name': obj.part_type.name}
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_process_info(self, obj):
        if obj.process:
            return {'id': obj.process.id, 'name': obj.process.name}
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_step_info(self, obj):
        if obj.step:
            return {'id': obj.step.id, 'name': obj.step.name}
        return None


class ResolvedSamplingRuleSetSerializer(serializers.ModelSerializer):
    """Resolved sampling ruleset serializer"""
    rules = SamplingRuleSerializer(many=True, read_only=True)

    class Meta:
        model = SamplingRuleSet
        fields = ["id", "name", "rules", "fallback_duration"]


# Schema shape for Step.get_resolved_sampling_rules() output. The model method
# returns a stub object with null fields when there is no bound ruleset, so the
# shape diverges from the model-backed serializer above (which assumes a real row).
_RESOLVED_RULE_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "rule_type": {"type": "string"},
        "value": {"type": "integer", "nullable": True},
        "order": {"type": "integer"},
    },
}

_CAPA_INFO_SCHEMA = {
    "type": "object",
    "nullable": True,
    "required": ["id", "capa_number", "problem_statement"],
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "capa_number": {"type": "string"},
        "problem_statement": {"type": "string"},
    },
}

_RESOLVED_ACTIVE_RULESET_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "format": "uuid", "nullable": True},
        "name": {"type": "string", "nullable": True},
        "rules": {"type": "array", "items": _RESOLVED_RULE_SCHEMA},
        "fallback_duration": {"type": "integer", "nullable": True},
        "tighten_after": {"type": "integer", "nullable": True},
        "gate_metric": {"type": "string"},
        "gate_threshold": {"type": "string", "nullable": True},
        "gate_window": {"type": "string"},
        "gate_window_n": {"type": "integer", "nullable": True},
        "gate_min_sample": {"type": "integer", "nullable": True},
        "gate_actions": {"type": "array", "items": {"type": "string"}},
        "gate_capa_type": {"type": "string"},
        "gate_capa_severity": {"type": "string"},
        "gate_approval_template": {"type": "string", "format": "uuid", "nullable": True},
        "aql": {"type": "string", "nullable": True},
        "inspection_level": {"type": "string"},
        "severity": {"type": "string"},
        "strategy": {"type": "string"},
        # Z1.9 variables plans measure one numeric characteristic. Emitted by
        # get_resolved_sampling_rules but omitted here, which is why the sampling
        # editor had to read the whole ruleset through `as any`.
        "variables_characteristic": {"type": "string", "format": "uuid", "nullable": True},
    },
}

_RESOLVED_FALLBACK_RULESET_SCHEMA = {
    "type": "object",
    "nullable": True,
    "properties": {
        "id": {"type": "string", "format": "uuid", "nullable": True},
        "name": {"type": "string", "nullable": True},
        "rules": {"type": "array", "items": _RESOLVED_RULE_SCHEMA},
    },
}


class StepWithResolvedRulesSerializer(SecureModelMixin):
    """Step with resolved sampling rules (for flow editor)"""
    active_ruleset = serializers.SerializerMethodField()
    fallback_ruleset = serializers.SerializerMethodField()
    part_type_name = serializers.CharField(source="part_type.name", read_only=True)
    part_type_info = serializers.SerializerMethodField()

    class Meta:
        model = Steps
        fields = ["id", "name", "operation_number", "description", "expected_duration", "part_type",
                  "part_type_name", "part_type_info", "active_ruleset", "fallback_ruleset",
                  "sampling_required", "min_sampling_rate", "created_at", "updated_at", "archived"]

    @extend_schema_field({
        "type": "object",
        "properties": {
            "id": {"type": "string", "format": "uuid"},
            "name": {"type": "string"},
        },
    })
    def get_part_type_info(self, obj):
        """Return basic part type info"""
        if obj.part_type:
            return {"id": obj.part_type.id, "name": obj.part_type.name}
        return {}

    @extend_schema_field(_RESOLVED_ACTIVE_RULESET_SCHEMA)
    def get_active_ruleset(self, step):
        """Use model method for resolved sampling rules"""
        resolved = step.get_resolved_sampling_rules()
        return resolved.get('active_ruleset')

    @extend_schema_field(_RESOLVED_FALLBACK_RULESET_SCHEMA)
    def get_fallback_ruleset(self, step):
        """Use model method for resolved sampling rules"""
        resolved = step.get_resolved_sampling_rules()
        return resolved.get('fallback_ruleset')


# ===== SAMPLING RULES UPDATE SERIALIZERS =====

class SamplingRuleUpdateSerializer(serializers.Serializer):
    """Serializer for updating sampling rules on steps"""
    rule_type = serializers.ChoiceField(choices=SamplingRuleType.choices)
    value = serializers.IntegerField(allow_null=True, required=False)
    order = serializers.IntegerField()


class SamplingRuleWriteSerializer(serializers.Serializer):
    """Write serializer for sampling rules"""
    rule_type = serializers.ChoiceField(choices=SamplingRuleType.choices)
    value = serializers.IntegerField(allow_null=True, required=False)
    order = serializers.IntegerField()
    is_fallback = serializers.BooleanField(required=False)


class StepSamplingRulesUpdateSerializer(serializers.Serializer):
    """Update a step's sampling rules — plus its quality gate and acceptance plan,
    so the flow-editor dialog persists everything in one atomic call."""
    rules = SamplingRuleUpdateSerializer(many=True)
    fallback_rules = SamplingRuleUpdateSerializer(many=True, required=False)
    fallback_duration = serializers.IntegerField(required=False)
    tighten_after = serializers.IntegerField(
        required=False, allow_null=True,
        help_text="Consecutive failures before tightening to the fallback ruleset "
                  "(sets a CONSECUTIVE_FAILS + TIGHTEN_SAMPLING gate).")
    # Quality gate (set on the resulting primary ruleset).
    gate_metric = serializers.CharField(required=False, allow_blank=True)
    gate_threshold = serializers.DecimalField(max_digits=7, decimal_places=3, required=False, allow_null=True)
    gate_window = serializers.CharField(required=False, allow_blank=True)
    gate_window_n = serializers.IntegerField(required=False, allow_null=True)
    gate_min_sample = serializers.IntegerField(required=False, allow_null=True)
    gate_actions = serializers.ListField(child=serializers.CharField(), required=False)
    gate_capa_type = serializers.CharField(required=False, allow_blank=True)
    gate_capa_severity = serializers.CharField(required=False, allow_blank=True)
    gate_approval_template = serializers.UUIDField(required=False, allow_null=True)
    # Acceptance sampling (RECEIVING steps).
    # The sampling tables start at AQL 0.10; a lower one snapped up, ten times looser.
    aql = serializers.DecimalField(max_digits=5, decimal_places=3, required=False, allow_null=True,
                                   min_value=Decimal("0.10"))
    inspection_level = serializers.CharField(required=False, allow_blank=True)
    severity = serializers.CharField(required=False, allow_blank=True)
    strategy = serializers.CharField(required=False, allow_blank=True)
    variables_characteristic = serializers.UUIDField(required=False, allow_null=True)
    # Supplier scope for the (step, supplier) ruleset — Receiving Inspection Plans.
    # Null/absent = the supplier-agnostic plan (flow-editor steps + "all suppliers" RIPs).
    supplier = serializers.UUIDField(required=False, allow_null=True)

    def update_step_rules(self, step):
        """Use model method for applying sampling rules"""
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        vd = self.validated_data

        gate = {
            'gate_metric': vd.get('gate_metric', ''),
            'gate_threshold': vd.get('gate_threshold'),
            'gate_window': vd.get('gate_window', ''),
            'gate_window_n': vd.get('gate_window_n'),
            'gate_min_sample': vd.get('gate_min_sample'),
            'gate_actions': vd.get('gate_actions'),
            'gate_capa_type': vd.get('gate_capa_type', ''),
            'gate_capa_severity': vd.get('gate_capa_severity', ''),
            'gate_approval_template': vd.get('gate_approval_template'),
        }
        # Only treat acceptance as "provided" when at least one field was sent,
        # so editing a non-receiving step's rules doesn't wipe a plan.
        acceptance = None
        from Tracker.services.qms.acceptance_sampling import aql_refusal
        refusal = aql_refusal(vd.get('strategy', ''), vd.get('aql'))
        if refusal:
            raise serializers.ValidationError({'aql': refusal})
        if any(k in vd for k in ('aql', 'inspection_level', 'severity', 'strategy', 'variables_characteristic')):
            acceptance = {
                'aql': vd.get('aql'),
                'inspection_level': vd.get('inspection_level', ''),
                'severity': vd.get('severity', ''),
                'strategy': vd.get('strategy', ''),
                'variables_characteristic': vd.get('variables_characteristic'),
            }

        return step.apply_sampling_rules_update(
            rules_data=vd['rules'],
            fallback_rules_data=vd.get('fallback_rules', []),
            fallback_duration=vd.get('fallback_duration'),
            tighten_after=vd.get('tighten_after'),
            gate=gate, acceptance=acceptance, user=user,
            supplier=self._supplier(vd.get('supplier')))

    @staticmethod
    def _supplier(supplier_id):
        """The supplier company the id names (this tenant's), or None. Passed as text, the
        new ruleset's foreign key refused it (ValueError) on a per-supplier save."""
        if not supplier_id:
            return None
        supplier = Companies.objects.filter(pk=supplier_id).first()  # tenant-safe: .objects auto-scopes
        if supplier is None:
            raise serializers.ValidationError({'supplier': "No such supplier."})
        return supplier


class StepSamplingRulesWriteSerializer(serializers.Serializer):
    """Write serializer for step sampling rules"""
    rules = SamplingRuleWriteSerializer(many=True)
    fallback_rules = SamplingRuleWriteSerializer(many=True, required=False)
    fallback_duration = serializers.IntegerField(required=False)
    tighten_after = serializers.IntegerField(
        required=False, allow_null=True,
        help_text="Consecutive failures before tightening to the fallback ruleset "
                  "(sets a CONSECUTIVE_FAILS + TIGHTEN_SAMPLING gate).")

    def save(self, step: Steps):
        """Use the model method for applying sampling rules"""
        user = self.context["request"].user

        rules = self.validated_data["rules"]
        fallback_data = self.validated_data.get("fallback_rules", [])
        duration = self.validated_data.get("fallback_duration")

        return step.apply_sampling_rules_update(rules_data=rules, fallback_rules_data=fallback_data,
                                                fallback_duration=duration,
                                                tighten_after=self.validated_data.get("tighten_after"),
                                                user=user)


class StepSamplingRulesResponseSerializer(serializers.Serializer):
    """Response serializer for sampling rules updates"""
    detail = serializers.CharField()
    ruleset_id = serializers.UUIDField()
    step_id = serializers.UUIDField()


# ===== SAMPLING ANALYTICS SERIALIZERS =====

class SamplingAnalyticsSerializer(SecureModelMixin):
    """Enhanced sampling analytics serializer using model properties"""
    ruleset_info = serializers.SerializerMethodField()
    work_order_info = serializers.SerializerMethodField()
    effectiveness = serializers.FloatField(source='sampling_effectiveness', read_only=True)
    is_compliant = serializers.BooleanField(read_only=True)

    # Legacy compatibility fields
    ruleset_name = serializers.CharField(source="ruleset.name", read_only=True)
    work_order_erp = serializers.CharField(source="work_order.ERP_id", read_only=True)
    sampling_effectiveness = serializers.FloatField(read_only=True)

    class Meta:
        model = SamplingAnalytics
        fields = ('id', 'parts_sampled', 'parts_total', 'defects_found', 'actual_sampling_rate', 'target_sampling_rate',
                  'variance', 'effectiveness', 'is_compliant', 'ruleset', 'ruleset_info', 'work_order',
                  'work_order_info', 'created_at', 'ruleset_name', 'work_order_erp',
                  'sampling_effectiveness', 'archived')
        read_only_fields = (
            'created_at', 'effectiveness', 'is_compliant', 'ruleset_info', 'work_order_info',
            'ruleset_name', 'work_order_erp', 'sampling_effectiveness')

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_ruleset_info(self, obj):
        if obj.ruleset:
            return {'id': obj.ruleset.id, 'name': obj.ruleset.name, 'version': obj.ruleset.version}
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_work_order_info(self, obj):
        if obj.work_order:
            return {'id': obj.work_order.id, 'ERP_id': obj.work_order.ERP_id, 'status': obj.work_order.workorder_status}
        return {}


class SamplingAuditLogSerializer(serializers.ModelSerializer):
    """Sampling audit log serializer"""
    part_erp_id = serializers.CharField(source="part.ERP_id", read_only=True)
    rule_type = serializers.CharField(source="rule.rule_type", read_only=True)
    work_order_erp = serializers.CharField(source="part.work_order.ERP_id", read_only=True)

    class Meta:
        model = SamplingAuditLog
        fields = ["id", "part", "part_erp_id", "rule", "rule_type", "hash_input", "hash_output", "sampling_decision",
                  "timestamp", "ruleset_type", "work_order_erp"]
        read_only_fields = ["id", "timestamp"]


class SamplingTriggerStateSerializer(SecureModelMixin):
    """Sampling trigger state serializer"""
    ruleset_name = serializers.CharField(source="ruleset.name", read_only=True)
    work_order_erp = serializers.CharField(source="work_order.ERP_id", read_only=True)
    step_name = serializers.CharField(source="step.name", read_only=True)
    triggered_by_status = serializers.CharField(source="triggered_by.status", read_only=True)

    class Meta:
        model = SamplingTriggerState
        fields = ["id", "ruleset", "ruleset_name", "work_order", "work_order_erp", "step", "step_name", "active",
                  "triggered_by", "triggered_by_status", "triggered_at", "success_count", "fail_count",
                  "parts_inspected"]
        read_only_fields = ["id", "triggered_at"]


# Legacy NotificationScheduleSerializer + NotificationPreferenceSerializer
# removed. The only consumer was `NotificationPreferenceViewSet` (also
# removed); the customer-facing weekly setup now uses the
# `NotificationSchedule` system via per-scope serializers in
# `Tracker.serializers.notification_schedule`.


class NCRMemberSerializer(serializers.Serializer):
    """One thing an NCR covers — a part, or a rejected lot quantity — and its latest
    decision."""
    part_id = serializers.UUIDField(allow_null=True)
    erp_id = serializers.CharField(allow_null=True)
    part_status = serializers.CharField(allow_null=True)
    material_lot_id = serializers.UUIDField(allow_null=True)
    lot_number = serializers.CharField(allow_null=True)
    disposition_id = serializers.UUIDField(allow_null=True)
    disposition_number = serializers.CharField(allow_null=True)
    disposition_type = serializers.CharField(allow_null=True)
    current_state = serializers.CharField(allow_null=True)
    # Still waiting for a decision — what `decide` offers.
    awaiting_decision = serializers.BooleanField()
    # Not held: a failed load's part already past the step, or a part already gone.
    held = serializers.BooleanField()
    # A customer's returned unit (customer returns): Return to customer applies to it only.
    is_returned_unit = serializers.BooleanField()
    core_destroy_required = serializers.BooleanField()
    # Where it went, if it shipped — for an escape found after delivery.
    shipment_number = serializers.CharField(allow_null=True)
    customer_name = serializers.CharField(allow_null=True)
    # A whole-lot reject request: the outcome asked for, confirmed or declined on the lot.
    requested = serializers.BooleanField()


class NCRRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    ncr_number = serializers.CharField()


class NCRReportRefSerializer(serializers.Serializer):
    """A failed inspection record on the NCR."""
    id = serializers.UUIDField()
    report_number = serializers.CharField()
    status = serializers.CharField()
    part_erp_id = serializers.CharField(allow_null=True)
    created_at = serializers.DateTimeField()
    # Withdrawn (a voided capture): it takes no later findings.
    superseded = serializers.BooleanField()
    defects = serializers.ListField(child=serializers.CharField(),
                                    help_text="What was found, e.g. \"Bore oversize ×2 (Major)\".")


class NCRTodoSerializer(serializers.Serializer):
    """What an open NCR still needs from its owner."""
    awaiting_decision = serializers.IntegerField(help_text="Decisions not yet made.")
    containment_needed = serializers.BooleanField(
        help_text="Major/Critical with no containment recorded: its decisions can't close.")
    capa_decision_needed = serializers.BooleanField()
    decided_to_close = serializers.IntegerField(help_text="Decided, not yet closed.")
    at_mrb = serializers.BooleanField(help_text="A part under it is held at MRB.")


class NCRSerializer(SecureModelMixin):
    """An NCR: what is wrong, its containment and CAPA decision, and what it covers.
    The header (description, severity, containment) is editable while it is open;
    severity may only rise once anything under it is decided (approval_lock)."""
    severity_display = serializers.CharField(source='get_severity_display', read_only=True)
    state_display = serializers.CharField(source='get_state_display', read_only=True)
    step_name = serializers.CharField(source='step.name', read_only=True, allow_null=True)
    work_order_erp_id = serializers.CharField(source='work_order.ERP_id', read_only=True, allow_null=True)
    raised_by_name = serializers.SerializerMethodField()
    containment_completed_by_name = serializers.SerializerMethodField()
    containment_performed_by_name = serializers.SerializerMethodField()
    capa_decided_by_name = serializers.SerializerMethodField()
    members = serializers.SerializerMethodField()
    customer_returns = serializers.SerializerMethodField()
    reports = serializers.SerializerMethodField()
    report_ids = serializers.SerializerMethodField()
    capa_ids = serializers.PrimaryKeyRelatedField(source='capas', many=True, read_only=True)
    capa_refs = serializers.SerializerMethodField()
    combined_into_number = serializers.CharField(source='combined_into.ncr_number', read_only=True,
                                                 allow_null=True)
    combined_from = serializers.SerializerMethodField()
    assigned_to_name = serializers.SerializerMethodField()
    todo = serializers.SerializerMethodField()
    containment_corrected_by_name = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_containment_corrected_by_name(self, obj):
        return self._name(obj.containment_corrected_by)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_assigned_to_name(self, obj):
        return self._name(obj.assigned_to)

    @extend_schema_field(NCRTodoSerializer)
    def get_todo(self, obj):
        from Tracker.services.qms.ncr import todo
        return todo(obj)

    class Meta:
        model = NCR
        fields = (
            'id', 'ncr_number', 'state', 'state_display', 'closed_at',
            'description', 'severity', 'severity_display',
            'step', 'step_name', 'work_order', 'work_order_erp_id', 'batch_execution',
            'raised_by', 'raised_by_name', 'assigned_to', 'assigned_to_name', 'todo',
            'containment_action', 'containment_completed_at', 'containment_completed_by',
            'containment_completed_by_name', 'containment_performed_by', 'containment_performed_by_name',
            'containment_original_action', 'containment_corrected_at', 'containment_corrected_by',
            'containment_corrected_by_name', 'containment_correction_reason',
            'capa_decision', 'capa_decision_note', 'capa_decided_by', 'capa_decided_by_name',
            'capa_decided_at',
            'members', 'customer_returns', 'reports', 'report_ids', 'capa_ids', 'capa_refs',
            'combined_into', 'combined_into_number', 'combined_from', 'header_by_hand',
            'created_at', 'updated_at', 'archived',
        )
        read_only_fields = (
            'ncr_number', 'state', 'closed_at', 'step', 'work_order', 'batch_execution', 'raised_by',
            'combined_into', 'header_by_hand',
            # Owner changes through `assign`, which moves its open decisions with it.
            'assigned_to',
            'containment_completed_at', 'containment_completed_by',
            'containment_original_action', 'containment_corrected_at', 'containment_corrected_by',
            'containment_correction_reason',
            'capa_decision', 'capa_decision_note', 'capa_decided_by', 'capa_decided_at',
            'created_at', 'updated_at', 'archived',
        )

    def update(self, instance, validated_data):
        # Recorded containment changes only by a correction (the correct-containment action).
        from Tracker.services.qms.ncr import recorded_containment_refusal
        refusal = recorded_containment_refusal(instance, validated_data)
        if refusal:
            raise serializers.ValidationError({'containment_action': refusal})
        # A person wrote what's wrong: from now on it's theirs, not the records'.
        if any(k in validated_data for k in ('description', 'severity')):
            validated_data['header_by_hand'] = True
        return super().update(instance, validated_data)

    @staticmethod
    def _name(u):
        return u.display_name if u is not None else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_raised_by_name(self, obj):
        return self._name(obj.raised_by)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_containment_completed_by_name(self, obj):
        return self._name(obj.containment_completed_by)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_containment_performed_by_name(self, obj):
        return self._name(obj.containment_performed_by)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_capa_decided_by_name(self, obj):
        return self._name(obj.capa_decided_by)

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    def get_customer_returns(self, obj):
        """The customer returns this NCR holds: a return-to-customer decision is offered
        on it only then."""
        return [{'id': str(r.id), 'return_number': r.return_number,
                 'returned_part': str(r.returned_part_id)}
                for r in sorted(obj.customer_returns.all(), key=lambda r: r.return_number)]

    @extend_schema_field(NCRMemberSerializer(many=True))
    def get_members(self, obj):
        from Tracker.services.qms.ncr import destruction_for_ncrs, members
        # Which members need a destruction record, for every NCR on the page at once.
        ctx = self.context
        if obj.pk not in ctx.get('ncr_destroy_for', ()):
            parent = getattr(self, 'parent', None)
            rows = getattr(parent, 'instance', None) if parent is not None else None
            ncrs = list(rows) if rows is not None and not isinstance(rows, dict) else [obj]
            if obj not in ncrs:
                ncrs.append(obj)
            if not isinstance(ctx, dict):
                return members(obj)
            ctx['ncr_destroy_ids'] = destruction_for_ncrs(ncrs)
            ctx['ncr_destroy_for'] = {n.pk for n in ncrs}
        return members(obj, destroy_ids=ctx['ncr_destroy_ids'])

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    def get_capa_refs(self, obj):
        """The CAPAs linked to it, by number — what a person reads."""
        return [{'id': str(c.id), 'capa_number': c.capa_number}
                for c in sorted(obj.capas.all(), key=lambda c: c.capa_number)]

    @extend_schema_field(serializers.ListField(child=serializers.UUIDField()))
    def get_report_ids(self, obj):
        """The records' ids — the same ones `reports` lists (archived left out of both)."""
        return [r.id for r in obj.reports.all() if not r.archived]

    @extend_schema_field(NCRRefSerializer(many=True))
    def get_combined_from(self, obj):
        """NCRs combined into this one."""
        return [{'id': n.id, 'ncr_number': n.ncr_number} for n in obj.combined_from.order_by('created_at')]

    @extend_schema_field(NCRReportRefSerializer(many=True))
    def get_reports(self, obj):
        def found(r):
            # Defects found — not a rework's corrections (findings(); R5).
            return [f"{d.error_type.error_name}{f' ×{d.count}' if d.count > 1 else ''} ({d.get_severity_display()})"
                    for d in r.defects.findings().select_related('error_type')]
        return [{'id': r.id, 'report_number': r.report_number or '', 'status': r.status,
                 'part_erp_id': r.part.ERP_id if r.part_id else None, 'created_at': r.created_at,
                 'superseded': r.superseded_at is not None, 'defects': found(r)}
                for r in sorted((r for r in obj.reports.all() if not r.archived), key=lambda r: r.created_at)]


class CorrectContainmentSerializer(serializers.Serializer):
    """Correct recorded containment: the new wording, who did it, and why."""
    containment_action = serializers.CharField()
    containment_performed_by = TenantScopedPrimaryKeyRelatedField(queryset=User.objects.all(), allow_null=True,
                                                                  required=False)
    reason = serializers.CharField()


class AssignNCRSerializer(serializers.Serializer):
    """Give an NCR an owner (null: back to the queue)."""
    assigned_to = TenantScopedPrimaryKeyRelatedField(queryset=User.objects.all(), allow_null=True)


class CombineNCRsSerializer(serializers.Serializer):
    """Combine NCRs: `ncrs` move under `into`."""
    into = TenantScopedPrimaryKeyRelatedField(queryset=NCR.unscoped.all())
    ncrs = TenantScopedPrimaryKeyRelatedField(queryset=NCR.unscoped.all(), many=True)


class RaiseNCRSerializer(serializers.Serializer):
    """Raise one NCR over parts a person picks."""
    parts = TenantScopedPrimaryKeyRelatedField(queryset=Parts.unscoped.all(), many=True)
    description = serializers.CharField(help_text="What is wrong — the NCR's description.")
    severity = serializers.ChoiceField(choices=NCR.SEVERITY_CHOICES, required=False, default='MAJOR')
    defect_rows = DefectRowSerializer(many=True, required=False,
                                      help_text="What was found — the same on every part's failed record.")


class AddPartsToNCRSerializer(serializers.Serializer):
    """Put more parts on an open NCR."""
    parts = TenantScopedPrimaryKeyRelatedField(queryset=Parts.unscoped.all(), many=True)
    reason = serializers.CharField(required=False, allow_blank=True,
                                   help_text="Why these parts — written on each part's failed record.")
    defect_rows = DefectRowSerializer(many=True, required=False,
                                      help_text="What was found — the same on every added part's record.")


class AddDefectsToNCRSerializer(serializers.Serializer):
    """A finding made later, on one of the NCR's records."""
    report = TenantScopedPrimaryKeyRelatedField(queryset=QualityReports.unscoped.all())
    defect_rows = DefectRowSerializer(many=True)


class DispositionAffectedPartSerializer(serializers.Serializer):
    """A part the disposition's NCR covers — shown in the form's affected-parts panel so
    QA can see what else the nonconformance covers and where each stands."""
    id = serializers.UUIDField()
    erp_id = serializers.CharField()
    part_status = serializers.CharField()
    # Still waiting for a decision — what the NCR's decide offers.
    awaiting_decision = serializers.BooleanField()
    # The part's own (latest) disposition under the NCR.
    disposition_id = serializers.UUIDField(allow_null=True)
    disposition_number = serializers.CharField(allow_null=True)
    disposition_type = serializers.CharField(allow_null=True)


class QuarantineDispositionSerializer(SecureModelMixin):
    disposition_number = serializers.CharField(read_only=True)
    # The nonconformance this decides part of. What is wrong — description, severity,
    # containment — is the NCR's; these fields read and write it there.
    ncr_number = serializers.CharField(source='ncr.ncr_number', read_only=True, allow_null=True)
    description = serializers.CharField(source='ncr.description', required=False, allow_blank=True)
    severity = serializers.ChoiceField(source='ncr.severity', choices=NCR.SEVERITY_CHOICES, required=False)
    containment_action = serializers.CharField(source='ncr.containment_action', required=False, allow_blank=True)
    containment_completed_at = serializers.DateTimeField(source='ncr.containment_completed_at', read_only=True,
                                                         allow_null=True)
    containment_completed_by = serializers.PrimaryKeyRelatedField(source='ncr.containment_completed_by',
                                                                  read_only=True, allow_null=True)
    containment_performed_by = TenantScopedPrimaryKeyRelatedField(
        source='ncr.containment_performed_by', queryset=User.objects.all(), required=False, allow_null=True)
    # A failed load's NCR covers the load.
    batch_execution = serializers.PrimaryKeyRelatedField(source='ncr.batch_execution', read_only=True,
                                                         allow_null=True)
    part_erp_id = serializers.SerializerMethodField()
    assignee_name = serializers.SerializerMethodField()
    affected_parts = serializers.SerializerMethodField()
    choices_data = serializers.SerializerMethodField()
    resolution_completed_by_name = serializers.SerializerMethodField()
    step_info = serializers.SerializerMethodField()
    rework_limit_exceeded = serializers.SerializerMethodField()
    annotation_status = serializers.SerializerMethodField()
    can_be_completed = serializers.SerializerMethodField()
    completion_blockers = serializers.SerializerMethodField()
    # A core whose order requires destruction: a Scrap decision takes the record (12/15).
    core_destroy_required = serializers.SerializerMethodField()
    # Phase 1 enhancement fields
    severity_display = serializers.SerializerMethodField()
    containment_completed_by_name = serializers.SerializerMethodField()
    scrap_verified_by_name = serializers.SerializerMethodField()
    work_order_id = serializers.SerializerMethodField()
    work_order_erp_id = serializers.SerializerMethodField()
    decision_authorized_by_name = serializers.SerializerMethodField()
    # A decision carried out, on a lot or a part: final — changed only by a QA manager's
    # Correct decision (disposition.correct_decision), so the page doesn't offer Change.
    decision_final = serializers.SerializerMethodField()

    # Write-only intent: mark containment complete (stamps who recorded it and when).
    containment_completed = serializers.BooleanField(write_only=True, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The disposition decision (`disposition_type`) is an authorized act that
        # must go through the co-signable `decide` action, not a bare PATCH — so
        # it is writable only on create (the "opened with an initial disposition"
        # path, e.g. receiving RTV). On update it is read-only; DRF drops it from
        # input, and a type change must use POST .../decide/.
        if self.instance is not None:
            self.fields['disposition_type'].read_only = True

    # A rejected material lot (receiving), when the disposition is about one.
    material_lot_number = serializers.CharField(source='material_lot.lot_number', read_only=True, allow_null=True)
    # Who put it up: the NCR's raiser — for a whole-lot reject request, the inspector.
    raised_by_name = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_raised_by_name(self, obj):
        u = obj.ncr.raised_by if obj.ncr_id else None
        return u.display_name if u is not None else None

    @extend_schema_field(serializers.BooleanField())
    def get_decision_final(self, obj):
        from Tracker.services.qms.part_decisions import carried_out
        return bool(obj.is_decided and carried_out(obj, fresh=False))

    class Meta:
        model = QuarantineDisposition
        fields = (
            # Core fields
            'id', 'disposition_number', 'ncr', 'ncr_number',
            'current_state', 'disposition_type', 'severity', 'severity_display',
            'assigned_to', 'due_date', 'description', 'resolution_notes',
            # Resolution tracking
            'resolution_completed', 'resolution_completed_by', 'resolution_completed_by_name',
            'resolution_completed_at',
            # Decision authorization (who authorized the disposition_type decision)
            'decision_authorized_by', 'decision_authorized_at', 'decision_authorized_by_name',
            # Containment tracking
            'containment_action', 'containment_completed_at', 'containment_completed_by',
            'containment_completed_by_name', 'containment_completed', 'containment_performed_by',
            'resolution_performed_by',
            # Customer approval tracking
            'requires_customer_approval', 'customer_approval_received',
            'customer_approval_reference', 'customer_approval_date',
            # Scrap verification (Phase 2 UI, but fields included)
            'scrap_verified', 'scrap_verification_method', 'scrap_verified_by',
            'scrap_verified_by_name', 'scrap_verified_at',
            # Relationships
            'part', 'core_destroy_required', 'material_lot', 'material_lot_number', 'quantity', 'raised_by_name',
            # Set by a reject after acceptance (lot_reject.reject_remainder), read on the page
            'supplier_caused',
            'batch_execution', 'step', 'step_info', 'rework_attempt_at_step',
            'rework_limit_exceeded', 'quality_reports',
            # MRB: the step whose visit cap sent the part here (set by the engine)
            'escalated_from_step',
            # Everything the NCR covers, and where each part stands
            'affected_parts',
            # WO denormalization (for frontend exception → WO linking)
            'work_order_id', 'work_order_erp_id',
            # Computed
            'part_erp_id', 'assignee_name', 'choices_data', 'annotation_status',
            'can_be_completed', 'completion_blockers', 'decision_final',
            # SecureModel timestamps — a disposition's whole job is tracking a
            # decision over time, so "opened at" / "last touched" are core, not
            # incidental. Read-only (auto-managed by SecureModel.save).
            'created_at', 'updated_at',
            'archived',
        )

        read_only_fields = (
            # The NCR is services/qms/ncr.py's to set (the report's, the part's open
            # one, or a new one).
            'ncr',
            'disposition_number', 'assignee_name', 'choices_data', 'step_info', 'rework_limit_exceeded',
            'annotation_status', 'can_be_completed', 'completion_blockers', 'decision_final',
            'severity_display', 'containment_completed_by_name', 'scrap_verified_by_name',
            'work_order_id', 'work_order_erp_id', 'affected_parts', 'escalated_from_step',
            'supplier_caused',
            # Decision authority is recorded by the `decide` service, never by a
            # direct write.
            'decision_authorized_by', 'decision_authorized_at', 'decision_authorized_by_name',
            # Who RECORDED containment, scrap verification and resolution is stamped
            # by the server (services.qms.disposition); the forms set the optional
            # *_performed_by instead (user decision 2026-10-07). Writable, anyone
            # could be named as having completed or verified a step.
            'scrap_verified_by', 'scrap_verified_at',
            'resolution_completed', 'resolution_completed_by', 'resolution_completed_at',
            'created_at', 'updated_at',
        )

    @extend_schema_field(DispositionAffectedPartSerializer(many=True))
    def get_affected_parts(self, obj):
        """The parts the disposition's NCR covers, when it covers more than this one
        (empty otherwise). Lets the form show the rest of the nonconformance."""
        if not obj.ncr_id:
            return []
        from Tracker.services.qms.ncr import members
        # Not shown here: no destruction lookup per row (sweep 2026-12-15).
        rows = [m for m in members(obj.ncr, destroy_ids=frozenset()) if m['part_id']]
        if len(rows) < 2:
            return []
        return [{
            'id': m['part_id'], 'erp_id': m['erp_id'], 'part_status': m['part_status'],
            'awaiting_decision': m['awaiting_decision'], 'disposition_id': m['disposition_id'],
            'disposition_number': m['disposition_number'], 'disposition_type': m['disposition_type'],
        } for m in rows]

    def _work_order(self, obj):
        # Part dispositions carry the WO through the part; anything else through its
        # NCR (a failed load's). Both may be absent (lot-reject dispositions) → None.
        if obj.part_id and getattr(obj.part, 'work_order_id', None):
            return obj.part.work_order
        if obj.ncr_id and obj.ncr.work_order_id:
            return obj.ncr.work_order
        return None

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_work_order_id(self, obj):
        wo = self._work_order(obj)
        return str(wo.id) if wo else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_work_order_erp_id(self, obj):
        wo = self._work_order(obj)
        return wo.ERP_id if wo else None

    def create(self, validated_data):
        # A type given on create is the disposition DECISION, so it goes through the
        # same authorized path as POST .../decide/ (decide_disposition records
        # who authorized it) — never straight into save(), which applies it to the
        # part (USE_AS_IS -> READY_FOR_NEXT_STEP) with nobody authorizing it. The
        # caller must hold approve_disposition; without it, open the disposition and
        # have it decided (with a co-signer) through `decide`.
        disposition_type = validated_data.pop('disposition_type', None)
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if disposition_type and not (user and user.has_tenant_perm('approve_disposition')):
            raise serializers.ValidationError({'disposition_type': [
                "Choosing the disposition needs approve_disposition. Open the disposition "
                "without a type, then decide it (a co-signer can authorize)."]})
        containment_done = validated_data.pop('containment_completed', False)
        scrap_verified = validated_data.pop('scrap_verified', None)
        # Under the NCR its reports are on, else its part's open one, else a new one
        # carrying the header given here.
        from rest_framework.exceptions import PermissionDenied
        from Tracker.services.qms.ncr import HeaderRefused, ncr_for_new_disposition
        try:
            validated_data['ncr'] = ncr_for_new_disposition(
                part=validated_data.get('part'), reports=validated_data.get('quality_reports') or [],
                step=validated_data.get('step'), user=user, header=validated_data.pop('ncr', {}) or {})
        except HeaderRefused as e:
            raise PermissionDenied(str(e))
        except ValueError as e:
            raise serializers.ValidationError({'severity': [str(e)]})
        instance = super().create(validated_data)
        self._record_stamps(instance, user, containment_done, scrap_verified)
        if disposition_type:
            from Tracker.services.qms.disposition import decide_disposition
            try:
                instance = decide_disposition(
                    instance, disposition_type=disposition_type, authorized_by=user,
                    customer_approval={
                        'reference': validated_data.get('customer_approval_reference'),
                        'date': validated_data.get('customer_approval_date'),
                    })
            except ValueError as e:
                raise serializers.ValidationError({'disposition_type': [str(e)]})
        self._route_if_rework(instance)
        return instance

    def update(self, instance, validated_data):
        # Closing isn't an edit: it goes through the `close` action
        # (complete_disposition_resolution), and the approval lock refuses a PATCH
        # that changes current_state before it gets here.
        # `disposition_type` is read-only here, so DRF used to drop a changed type and
        # answer 200 with it unchanged — the edit looked saved. Refuse it instead; the
        # same value (a form re-sending the record) passes.
        # Resolution notes are the decision's record: added to, never replaced. A
        # re-decision's note used to overwrite the reasoning for the first one, leaving
        # only the audit log to say why it was once Scrap (walk 2026-10-22). Text that
        # keeps what was there (the form re-sends it with an addition) passes as is.
        if 'resolution_notes' in validated_data:
            old = (instance.resolution_notes or '').strip()
            new = (validated_data['resolution_notes'] or '').strip()
            if old and new != old and not new.startswith(old):
                # A stale copy (the form re-sending what it loaded, before Decide
                # appended to it) is already in there: keep what's stored.
                validated_data['resolution_notes'] = (
                    old if (not new or old.startswith(new)) else f"{old}\n{new}")
        sent = (getattr(self, 'initial_data', None) or {}).get('disposition_type')
        if sent not in (None, '') and sent != (instance.disposition_type or ''):
            raise serializers.ValidationError({'disposition_type': [
                "The disposition is decided through Decide, which records who authorized "
                "it (a co-signer can authorize) — it can't be changed by editing the record."]})
        # A form that re-sends the record after Decide carries the approval date it
        # loaded (null, before the decision stamped one) — it wiped the date the
        # decision recorded. A recorded approval date isn't cleared by an edit.
        if ('customer_approval_date' in validated_data
                and validated_data['customer_approval_date'] is None
                and instance.customer_approval_date is not None):
            validated_data.pop('customer_approval_date')
        containment_done = validated_data.pop('containment_completed', False)
        scrap_verified = validated_data.pop('scrap_verified', None)
        header = validated_data.pop('ncr', {}) or {}
        if header and instance.ncr_id:
            # The NCR's header is change_ncr's, here as on the NCR (user ruling 2026-11-17).
            # Echoed unchanged by a form, it isn't an edit.
            header = {k: v for k, v in header.items()
                      if getattr(instance.ncr, f"{k}_id" if k == 'containment_performed_by' else k)
                      != (getattr(v, 'pk', v))}
            user = getattr(self.context.get('request'), 'user', None)
            if header and not (user and user.has_tenant_perm('change_ncr')):
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied(f"What's wrong on {instance.ncr.ncr_number} — its description, "
                                       "severity and containment — is edited by a lead or QA.")
        if header and instance.ncr_id:
            # The NCR's own lock: closed, or severity lowered once anything is decided.
            from Tracker.services.core.approval_lock import edit_refusal
            why = edit_refusal(instance.ncr, {k: getattr(v, 'pk', v) for k, v in header.items()})
            if why:
                raise serializers.ValidationError(why)
            # Recorded containment changes only by a correction, here as on the NCR.
            from Tracker.services.qms.ncr import recorded_containment_refusal
            why = recorded_containment_refusal(instance.ncr, header)
            if why:
                raise serializers.ValidationError(why)
            for k, v in header.items():
                setattr(instance.ncr, k, v)
            instance.ncr.header_by_hand = True
            instance.ncr.save(update_fields=[*header, 'header_by_hand', 'updated_at'])
        instance = super().update(instance, validated_data)
        user = getattr(self.context.get('request'), 'user', None)
        self._record_stamps(instance, user, containment_done, scrap_verified)
        self._route_if_rework(instance)
        return instance

    def _record_stamps(self, instance, user, containment_done, scrap_verified):
        from Tracker.services.qms.disposition import record_scrap_verification
        from Tracker.services.qms.ncr import record_containment_complete
        if containment_done and instance.ncr_id and not instance.ncr.containment_completed_at \
                and not (user and user.has_tenant_perm('change_ncr')):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied(f"Containment on {instance.ncr.ncr_number} is recorded by a lead or QA.")
        try:
            if containment_done and instance.ncr_id:
                record_containment_complete(instance.ncr, user)
            if scrap_verified is not None and scrap_verified != instance.scrap_verified:
                record_scrap_verification(instance, user, verified=scrap_verified)
        except ValueError as e:
            # The sentence stands on its own; keyed to the write-only flag it read
            # "containment completed: Describe the containment action…".
            raise serializers.ValidationError(str(e))

    def _route_if_rework(self, instance):
        """2b (lifecycle Y): when QA's decision is REWORK/REPAIR, route the part to
        its in-process rework step now — it's split off the lot and moved there.
        The disposition stays IN_PROGRESS until the rework is re-inspected (2e
        closes it then). Idempotent + best-effort: a routing failure (e.g. the
        rework step lacks an inspection substep, per 2d) must not fail the save —
        the part stays REWORK_NEEDED for manual routing via the control page."""
        from Tracker.services.qms.disposition import route_after_decision
        route_after_decision(instance, getattr(self.context.get('request'), 'user', None))

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_part_erp_id(self, obj):
        """The part's serial — for lists that name the disposition by what it's about."""
        return obj.part.ERP_id if obj.part_id else None

    @extend_schema_field(serializers.CharField())
    def get_assignee_name(self, obj):
        """Get formatted full name or fallback to username"""
        if obj.assigned_to:
            return obj.assigned_to.get_full_name().strip() or obj.assigned_to.username
        else:
            return ""

    @extend_schema_field(serializers.CharField())
    def get_resolution_completed_by_name(self, obj):
        return obj.resolution_completed_by.display_name if obj.resolution_completed_by else ""

    @extend_schema_field(serializers.CharField())
    def get_decision_authorized_by_name(self, obj):
        return obj.decision_authorized_by.display_name if obj.decision_authorized_by else ""

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_choices_data(self, obj):
        return {
            'state_choices': QuarantineDisposition.STATE_CHOICES,
            'disposition_type_choices': QuarantineDisposition.DISPOSITION_TYPES,
            'severity_choices': NCR.SEVERITY_CHOICES,
        }

    @extend_schema_field(serializers.CharField())
    def get_severity_display(self, obj):
        """The NCR's severity, in words"""
        return obj.ncr.get_severity_display() if obj.ncr_id else ""

    @extend_schema_field(serializers.CharField())
    def get_containment_completed_by_name(self, obj):
        """Who recorded the NCR's containment"""
        by = obj.ncr.containment_completed_by if obj.ncr_id else None
        return by.display_name if by else ""

    @extend_schema_field(serializers.CharField())
    def get_scrap_verified_by_name(self, obj):
        """Get name of user who verified scrap"""
        return obj.scrap_verified_by.display_name if obj.scrap_verified_by else ""

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_step_info(self, obj):
        if obj.step:
            return {'id': obj.step.id, 'name': obj.step.name, 'description': obj.step.description}
        return None

    @extend_schema_field(serializers.BooleanField())
    def get_rework_limit_exceeded(self, obj):
        """Check if rework limit is exceeded for this step"""
        return obj.check_rework_limit_exceeded()

    @extend_schema_field(serializers.DictField())
    def get_annotation_status(self, obj):
        """Get 3D annotation status for this disposition"""
        has_pending, pending_reports = obj.has_pending_annotations()
        return {
            'has_pending': has_pending,
            'pending_count': len(pending_reports),
            'pending_report_ids': pending_reports,
        }

    @extend_schema_field(serializers.BooleanField())
    def get_can_be_completed(self, obj):
        """Check if disposition can be completed/closed"""
        return obj.can_be_completed()

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_completion_blockers(self, obj):
        """Get list of reasons preventing completion"""
        return obj.get_completion_blockers()

    @extend_schema_field(serializers.BooleanField())
    def get_core_destroy_required(self, obj):
        # Answered for the whole list at once: per row it grew the list and Needs-you by
        # two queries a row (sweep 2026-12-15).
        from Tracker.services.reman.core import needs_destruction_in_list
        return needs_destruction_in_list(self, obj)


# ===== SUPPLIER QUALIFICATION (ASL) =====

class SupplierQualificationSerializer(SecureModelMixin):
    qualification_number = serializers.CharField(read_only=True)
    supplier = TenantScopedPrimaryKeyRelatedField(queryset=Companies.unscoped.all())
    part_type = TenantScopedPrimaryKeyRelatedField(
        queryset=PartTypes.unscoped.all(), required=False, allow_null=True)
    supplier_name = serializers.CharField(source='supplier.name', read_only=True)
    scope_display = serializers.CharField(read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = SupplierQualification
        fields = (
            'id', 'qualification_number', 'supplier', 'supplier_name',
            'scope_type', 'part_type', 'scope_label', 'scope_display',
            'status', 'status_display', 'basis', 'certification_type', 'effective_date', 'expiry_date',
            'approval_request', 'qualified_by', 'notes',
            'created_at', 'updated_at', 'archived',
        )
        read_only_fields = (
            'qualification_number', 'status', 'approval_request', 'qualified_by',
            'created_at', 'updated_at',
        )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        basis = attrs.get('basis', getattr(self.instance, 'basis', ''))
        cert = attrs.get('certification_type', getattr(self.instance, 'certification_type', ''))
        # A certificate the supplier holds is a record worth keeping only if it says which.
        if basis == 'CERTIFICATION' and not cert:
            raise serializers.ValidationError(
                {'certification_type': 'Say which certificate (ISO 9001, AS9100, …).'})
        if basis != 'CERTIFICATION' and cert:
            attrs['certification_type'] = ''  # only meaningful for a certification
        return attrs


class QualificationStatusSerializer(serializers.Serializer):
    """Resolved supplier standing for a scope (the `status` action response)."""
    qualified = serializers.BooleanField()
    status = serializers.CharField(allow_null=True)
    basis = serializers.CharField(allow_null=True)
    expiry_date = serializers.DateField(allow_null=True)
    days_to_expiry = serializers.IntegerField(allow_null=True)
    record_id = serializers.CharField(allow_null=True)


# ===== PART APPROVAL (PPAP / FAI) =====

class PartApprovalSerializer(SecureModelMixin):
    approval_number = serializers.CharField(read_only=True)
    part_type = TenantScopedPrimaryKeyRelatedField(queryset=PartTypes.unscoped.all())
    supplier = TenantScopedPrimaryKeyRelatedField(queryset=Companies.unscoped.all())
    part_type_name = serializers.CharField(source='part_type.name', read_only=True)
    supplier_name = serializers.CharField(source='supplier.name', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    approval_type_display = serializers.CharField(source='get_approval_type_display', read_only=True)

    class Meta:
        model = PartApproval
        fields = (
            'id', 'approval_number', 'part_type', 'part_type_name',
            'supplier', 'supplier_name',
            'approval_type', 'approval_type_display', 'reference',
            'status', 'status_display', 'effective_date', 'expiry_date',
            'approval_request', 'approved_by', 'notes',
            'created_at', 'updated_at', 'archived',
        )
        read_only_fields = (
            'approval_number', 'status', 'approval_request', 'approved_by',
            'created_at', 'updated_at',
        )


class PartApprovalStatusSerializer(serializers.Serializer):
    """Resolved (part_type, supplier) approval standing (the `status` action response)."""
    approved = serializers.BooleanField()
    status = serializers.CharField(allow_null=True)
    approval_type = serializers.CharField(allow_null=True)
    expiry_date = serializers.DateField(allow_null=True)
    days_to_expiry = serializers.IntegerField(allow_null=True)
    record_id = serializers.CharField(allow_null=True)


# ===== CAPA SERIALIZERS =====

class RootCauseSerializer(SecureModelMixin):
    """Root cause serializer"""
    category_display = serializers.CharField(source='get_category_display', read_only=True)
    role_display = serializers.CharField(source='get_role_display', read_only=True)
    rca_record_info = serializers.SerializerMethodField()

    class Meta:
        model = RootCause
        fields = (
            'id', 'rca_record', 'rca_record_info',
            'description', 'category', 'category_display',
            'role', 'role_display', 'sequence',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = ('created_at', 'updated_at')

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_rca_record_info(self, obj):
        if obj.rca_record:
            return {
                'id': obj.rca_record.id,
                'rca_method': obj.rca_record.rca_method,
                'capa_number': obj.rca_record.capa.capa_number if obj.rca_record.capa else None
            }
        return None


class FiveWhysSerializer(SecureModelMixin):
    """5 Whys RCA serializer"""
    rca_record_info = serializers.SerializerMethodField()

    class Meta:
        model = FiveWhys
        fields = (
            'id', 'rca_record', 'rca_record_info',
            'why_1_question', 'why_1_answer',
            'why_2_question', 'why_2_answer',
            'why_3_question', 'why_3_answer',
            'why_4_question', 'why_4_answer',
            'why_5_question', 'why_5_answer',
            'identified_root_cause',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = ('created_at', 'updated_at')

    def validate(self, attrs):
        """Root-cause analysis waits on a Major/Critical CAPA's approval."""
        from Tracker.services.qms.capa import capa_plan_refusal
        rca = attrs.get('rca_record') or getattr(self.instance, 'rca_record', None)
        refusal = capa_plan_refusal(rca.capa if rca else None)
        if refusal:
            raise serializers.ValidationError(refusal)
        return super().validate(attrs)

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_rca_record_info(self, obj):
        if obj.rca_record:
            return {
                'id': obj.rca_record.id,
                'capa_number': obj.rca_record.capa.capa_number if obj.rca_record.capa else None
            }
        return None


class FishboneSerializer(SecureModelMixin):
    """Fishbone diagram RCA serializer"""
    rca_record_info = serializers.SerializerMethodField()

    class Meta:
        model = Fishbone
        fields = (
            'id', 'rca_record', 'rca_record_info',
            'problem_statement',
            'man_causes', 'machine_causes', 'material_causes',
            'method_causes', 'measurement_causes', 'environment_causes',
            'identified_root_cause',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = ('created_at', 'updated_at')

    def validate(self, attrs):
        """Root-cause analysis waits on a Major/Critical CAPA's approval."""
        from Tracker.services.qms.capa import capa_plan_refusal
        rca = attrs.get('rca_record') or getattr(self.instance, 'rca_record', None)
        refusal = capa_plan_refusal(rca.capa if rca else None)
        if refusal:
            raise serializers.ValidationError(refusal)
        return super().validate(attrs)

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_rca_record_info(self, obj):
        if obj.rca_record:
            return {
                'id': obj.rca_record.id,
                'capa_number': obj.rca_record.capa.capa_number if obj.rca_record.capa else None
            }
        return None


class FiveWhysNestedSerializer(serializers.ModelSerializer):
    """Nested writable serializer for 5 Whys (used in RcaRecord create/update)"""
    class Meta:
        model = FiveWhys
        fields = (
            'why_1_question', 'why_1_answer',
            'why_2_question', 'why_2_answer',
            'why_3_question', 'why_3_answer',
            'why_4_question', 'why_4_answer',
            'why_5_question', 'why_5_answer',
            'identified_root_cause',
        )
        extra_kwargs = {
            'why_1_question': {'required': False, 'allow_blank': True, 'allow_null': True},
            'why_1_answer': {'required': False, 'allow_blank': True, 'allow_null': True},
            'why_2_question': {'required': False, 'allow_blank': True, 'allow_null': True},
            'why_2_answer': {'required': False, 'allow_blank': True, 'allow_null': True},
            'why_3_question': {'required': False, 'allow_blank': True, 'allow_null': True},
            'why_3_answer': {'required': False, 'allow_blank': True, 'allow_null': True},
            'why_4_question': {'required': False, 'allow_blank': True, 'allow_null': True},
            'why_4_answer': {'required': False, 'allow_blank': True, 'allow_null': True},
            'why_5_question': {'required': False, 'allow_blank': True, 'allow_null': True},
            'why_5_answer': {'required': False, 'allow_blank': True, 'allow_null': True},
            'identified_root_cause': {'required': False, 'allow_blank': True, 'allow_null': True},
        }


class FishboneNestedSerializer(serializers.ModelSerializer):
    """Nested writable serializer for Fishbone (used in RcaRecord create/update)"""
    # Accept string input for causes, will be converted to list in RcaRecordSerializer.create()
    man_causes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    machine_causes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    material_causes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    method_causes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    measurement_causes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    environment_causes = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = Fishbone
        fields = (
            'problem_statement',
            'man_causes', 'machine_causes', 'material_causes',
            'method_causes', 'measurement_causes', 'environment_causes',
            'identified_root_cause',
        )
        extra_kwargs = {
            'problem_statement': {'required': False, 'allow_blank': True, 'allow_null': True},
            'identified_root_cause': {'required': False, 'allow_blank': True, 'allow_null': True},
        }


class RcaRecordSerializer(SecureModelMixin):
    """RCA record serializer"""
    rca_method_display = serializers.CharField(source='get_rca_method_display', read_only=True)
    rca_review_status_display = serializers.CharField(source='get_rca_review_status_display', read_only=True)
    root_cause_verification_status_display = serializers.CharField(source='get_root_cause_verification_status_display', read_only=True)
    capa_info = serializers.SerializerMethodField()
    conducted_by_info = serializers.SerializerMethodField()
    root_cause_verified_by_info = serializers.SerializerMethodField()
    root_causes = RootCauseSerializer(many=True, read_only=True)
    five_whys = FiveWhysSerializer(read_only=True, allow_null=True)
    fishbone = FishboneSerializer(read_only=True, allow_null=True)
    # Writable nested fields for create/update
    five_whys_data = FiveWhysNestedSerializer(write_only=True, required=False)
    fishbone_data = FishboneNestedSerializer(write_only=True, required=False)

    class Meta:
        model = RcaRecord
        fields = (
            'id', 'capa', 'capa_info', 'rca_method', 'rca_method_display',
            'problem_description', 'root_cause_summary',
            'conducted_by', 'conducted_by_info', 'conducted_date',
            'rca_review_status', 'rca_review_status_display',
            'root_cause_verification_status', 'root_cause_verification_status_display',
            'root_cause_verified_at', 'root_cause_verified_by', 'root_cause_verified_by_info',
            'self_verified',
            'quality_reports', 'dispositions',
            'root_causes', 'five_whys', 'fishbone',
            'five_whys_data', 'fishbone_data',  # write-only fields
            'verification_notes',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = ('root_cause_verified_at', 'created_at', 'updated_at', 'self_verified',
                            'verification_notes')

    # Fishbone cause fields that arrive as strings and get split into lists.
    _FISHBONE_CAUSE_FIELDS = (
        'man_causes', 'machine_causes', 'material_causes',
        'method_causes', 'measurement_causes', 'environment_causes',
    )

    def _normalize_fishbone_causes(self, fishbone_data):
        """Input shape: cause fields arrive as newline/comma-separated strings.
        Storage shape: JSONField lists. Split here so the service receives
        already-normalized data."""
        if not fishbone_data:
            return fishbone_data
        for field in self._FISHBONE_CAUSE_FIELDS:
            causes_str = fishbone_data.get(field)
            if causes_str:
                fishbone_data[field] = [
                    c.strip()
                    for c in causes_str.replace('\n', ',').split(',')
                    if c.strip()
                ]
            else:
                fishbone_data[field] = []
        return fishbone_data

    def validate(self, attrs):
        """Root-cause analysis waits on a Major/Critical CAPA's approval."""
        from Tracker.services.qms.capa import capa_plan_refusal
        refusal = capa_plan_refusal(attrs.get('capa') or getattr(self.instance, 'capa', None))
        if refusal:
            raise serializers.ValidationError(refusal)
        return super().validate(attrs)

    def create(self, validated_data):
        from Tracker.services.qms.rca import create_rca_record
        five_whys_data = validated_data.pop('five_whys_data', None)
        fishbone_data = self._normalize_fishbone_causes(
            validated_data.pop('fishbone_data', None)
        )
        return create_rca_record(
            validated_data,
            five_whys_data=five_whys_data,
            fishbone_data=fishbone_data,
        )

    def update(self, instance, validated_data):
        from Tracker.services.qms.rca import update_rca_record
        five_whys_data = validated_data.pop('five_whys_data', None)
        fishbone_data = self._normalize_fishbone_causes(
            validated_data.pop('fishbone_data', None)
        )
        return update_rca_record(
            instance,
            validated_data,
            five_whys_data=five_whys_data,
            fishbone_data=fishbone_data,
        )

    @extend_schema_field(_CAPA_INFO_SCHEMA)
    def get_capa_info(self, obj):
        if obj.capa:
            return {
                'id': obj.capa.id,
                'capa_number': obj.capa.capa_number,
                'problem_statement': obj.capa.problem_statement
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_conducted_by_info(self, obj):
        if obj.conducted_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.conducted_by).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_root_cause_verified_by_info(self, obj):
        if obj.root_cause_verified_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.root_cause_verified_by).data
        return None


class CapaTaskAssigneeSerializer(SecureModelMixin):
    """CAPA task assignee serializer"""
    user_info = serializers.SerializerMethodField()
    task_info = serializers.SerializerMethodField()

    class Meta:
        model = CapaTaskAssignee
        fields = (
            'id', 'task', 'task_info', 'user', 'user_info',
            'status', 'completed_at', 'completion_notes',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = ('completed_at', 'created_at', 'updated_at')

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_user_info(self, obj):
        if obj.user:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.user).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_task_info(self, obj):
        if obj.task:
            return {
                'id': obj.task.id,
                'task_number': obj.task.task_number,
                'description': obj.task.description
            }
        return None


class CapaTasksSerializer(SecureModelMixin):
    """CAPA tasks serializer"""
    task_number = serializers.CharField(read_only=True)
    task_type_display = serializers.CharField(source='get_task_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    completion_mode_display = serializers.CharField(source='get_completion_mode_display', read_only=True)
    capa_info = serializers.SerializerMethodField()
    assigned_to_info = serializers.SerializerMethodField()
    completed_by_info = serializers.SerializerMethodField()
    assignees = CapaTaskAssigneeSerializer(many=True, read_only=True)
    is_overdue = serializers.SerializerMethodField()
    documents_info = serializers.SerializerMethodField()

    class Meta:
        model = CapaTasks
        fields = (
            'id', 'task_number', 'capa', 'capa_info',
            'task_type', 'task_type_display', 'description',
            'assigned_to', 'assigned_to_info', 'assignees',
            'completion_mode', 'completion_mode_display',
            'due_date', 'requires_signature', 'status', 'status_display',
            'completed_by', 'completed_by_info', 'completed_date', 'completion_notes', 'completion_signature',
            'is_overdue', 'documents_info', 'created_at', 'updated_at', 'archived'
        )
        read_only_fields = ('task_number', 'completed_date', 'completed_by', 'completion_signature', 'created_at', 'updated_at')

    def validate(self, attrs):
        """Starting or finishing a corrective/preventive task waits on a Major/Critical
        CAPA's approval; drafting the plan (tasks not yet started) doesn't."""
        from Tracker.services.qms.capa import task_work_refusal
        new_status = attrs.get('status')
        old_status = getattr(self.instance, 'status', None)
        # Completing a task is the complete action (signature, every assignee, the
        # stamps): an edit that set COMPLETED skipped all of it, and one that moved a
        # completed task back left its stamps behind (round-3 #1).
        if new_status == CapaTaskStatus.COMPLETED and old_status != CapaTaskStatus.COMPLETED:
            raise serializers.ValidationError(
                {'status': "Complete a task with Complete Task, which records its sign-off."})
        if (old_status == CapaTaskStatus.COMPLETED and new_status is not None
                and new_status != CapaTaskStatus.COMPLETED):
            raise serializers.ValidationError(
                {'status': "A completed task stays completed; add a new task for more work."})
        if new_status in (CapaTaskStatus.IN_PROGRESS, CapaTaskStatus.COMPLETED):
            probe = CapaTasks(
                capa=attrs.get('capa') or getattr(self.instance, 'capa', None),
                task_type=attrs.get('task_type') or getattr(self.instance, 'task_type', None))
            refusal = task_work_refusal(probe)
            if refusal:
                raise serializers.ValidationError({'status': refusal})
        return super().validate(attrs)

    @extend_schema_field(_CAPA_INFO_SCHEMA)
    def get_capa_info(self, obj):
        if obj.capa:
            return {
                'id': obj.capa.id,
                'capa_number': obj.capa.capa_number,
                'problem_statement': obj.capa.problem_statement
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_assigned_to_info(self, obj):
        if obj.assigned_to:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.assigned_to).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_completed_by_info(self, obj):
        if obj.completed_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.completed_by).data
        return None

    @extend_schema_field(serializers.BooleanField())
    def get_is_overdue(self, obj):
        """Check if task is overdue (on the plant's clock)"""
        from Tracker.services.core.clock import tenant_today
        if not obj.due_date:
            return False
        if obj.status == 'COMPLETED':
            return False
        return obj.due_date < tenant_today(obj.tenant)

    @extend_schema_field(serializers.DictField())
    def get_documents_info(self, obj):
        """Get summary of attached documents (primary GFK + secondary links)."""
        from Tracker.services.core.documents import documents_attached_to
        # A CAPA list page reads every task's documents in one pass (_CapaListSerializer);
        # alone, one read rather than a count and then a slice.
        page_docs = self.context.get('capa_task_documents')
        if page_docs is not None and str(obj.pk) in page_docs:
            docs = page_docs[str(obj.pk)]
        else:
            docs = list(documents_attached_to(obj))
        return {
            'count': len(docs),
            'items': [
                {
                    'id': doc.id,
                    'file_name': doc.file_name,
                    'file_url': doc.file.url if doc.file else None,
                    'upload_date': doc.upload_date.isoformat() if doc.upload_date else None,
                }
                for doc in docs[:5]  # Limit to first 5 for list views
            ]
        }


class CapaVerificationSerializer(SecureModelMixin):
    """CAPA verification serializer"""
    # Effectiveness verification is TWO stages: the *plan* (method + success
    # criteria) is created via normal CRUD; the *outcome* is recorded only through
    # the co-signable `verify` action, which runs the self-verification SoD check
    # and closes/reopens the CAPA (services.qms.capa.verify_capa_effectiveness).
    # So the outcome fields — effectiveness_result and verified_by (and the
    # service-stamped verification_date) — are read-only here: a bare PATCH can
    # neither record the outcome nor bypass the gate, and (being excluded from the
    # request) the plan-create POST no longer trips the zod "required" rejection.
    effectiveness_result = serializers.ChoiceField(
        choices=CapaVerification._meta.get_field('effectiveness_result').choices,
        read_only=True,
    )
    effectiveness_result_display = serializers.CharField(source='get_effectiveness_result_display', read_only=True)
    capa_info = serializers.SerializerMethodField()
    verified_by_info = serializers.SerializerMethodField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A verification belongs to the CAPA it verified; it can't be moved to another.
        if self.instance is not None:
            self.fields['capa'].read_only = True

    def validate_capa(self, capa):
        # A CAPA that's over (CAPA.is_open) has had its effectiveness decided: a new plan
        # on it could never be completed.
        if capa is not None and not capa.is_open:
            from Tracker.models import CapaStatus
            shown = CapaStatus(capa.computed_status).label.lower() if not capa.archived else "deleted"
            raise serializers.ValidationError(
                f"{capa.capa_number} is {shown} — it takes no new verification.")
        return capa

    class Meta:
        model = CapaVerification
        fields = (
            'id', 'capa', 'capa_info',
            'verification_method', 'verification_criteria', 'verification_date',
            'verified_by', 'verified_by_info',
            'effectiveness_result', 'effectiveness_result_display',
            'effectiveness_decided_at', 'verification_notes',
            'self_verified',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = ('effectiveness_decided_at', 'created_at', 'updated_at', 'self_verified',
                            # Outcome + attribution are recorded only by the `verify`
                            # action's service, never by a direct write.
                            'verified_by', 'verification_date')

    @extend_schema_field(_CAPA_INFO_SCHEMA)
    def get_capa_info(self, obj):
        if obj.capa:
            return {
                'id': obj.capa.id,
                'capa_number': obj.capa.capa_number,
                'problem_statement': obj.capa.problem_statement
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_verified_by_info(self, obj):
        if obj.verified_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.verified_by).data
        return None


class CapaNcrRefSerializer(serializers.Serializer):
    """An NCR a CAPA acts on."""
    id = serializers.UUIDField()
    ncr_number = serializers.CharField()
    state = serializers.CharField()
    description = serializers.CharField()


class _CapaListSerializer(serializers.ListSerializer):
    """Reads the documents of every task on the page in one pass, not two queries per
    task (slow-page review 2026-12-02)."""

    def to_representation(self, data):
        from Tracker.models import CapaTasks
        from Tracker.services.core.documents import documents_attached_to_many
        items = list(data.all() if hasattr(data, 'all') else data)
        task_ids = [t.pk for capa in items for t in capa.tasks.all()]
        self.child.context['capa_task_documents'] = documents_attached_to_many(CapaTasks, task_ids)
        return super().to_representation(items)


class CAPASerializer(SecureModelMixin):
    """CAPA main serializer"""
    capa_number = serializers.CharField(read_only=True)
    capa_type_display = serializers.CharField(source='get_capa_type_display', read_only=True)
    severity_display = serializers.CharField(source='get_severity_display', read_only=True)
    status = serializers.SerializerMethodField()
    status_display = serializers.SerializerMethodField()
    # The state in words, one rule with the CAPA report (CAPA.approval_status_label, R7).
    approval_status_display = serializers.CharField(source='approval_status_label', read_only=True)
    initiated_by_info = serializers.SerializerMethodField()
    assigned_to_info = serializers.SerializerMethodField()
    verified_by_info = serializers.SerializerMethodField()
    approved_by_info = serializers.SerializerMethodField()
    tasks = CapaTasksSerializer(many=True, read_only=True)
    rca_records = RcaRecordSerializer(many=True, read_only=True)
    verifications = CapaVerificationSerializer(many=True, read_only=True)
    completion_percentage = serializers.SerializerMethodField()
    is_overdue = serializers.SerializerMethodField()
    blocking_items = serializers.SerializerMethodField()
    # Why its plan can't be worked yet (capa.capa_plan_refusal), or null: the page gates
    # plan work on the service's one rule rather than re-reading approval_status.
    plan_refusal = serializers.SerializerMethodField()
    work_order_ids = serializers.SerializerMethodField()
    affected_part_ids = serializers.SerializerMethodField()
    ncr_refs = serializers.SerializerMethodField()
    # Names for the related items, so the page doesn't show their ids.
    part_erp_id = serializers.CharField(source='part.ERP_id', read_only=True, allow_null=True)
    step_name = serializers.CharField(source='step.name', read_only=True, allow_null=True)
    work_order_erp_id = serializers.CharField(source='work_order.ERP_id', read_only=True, allow_null=True)

    class Meta:
        model = CAPA
        list_serializer_class = _CapaListSerializer
        fields = (
            'id', 'capa_number', 'capa_type', 'capa_type_display',
            'severity', 'severity_display', 'status', 'status_display',
            'problem_statement', 'immediate_action',
            'initiated_by', 'initiated_by_info', 'initiated_date',
            'assigned_to', 'assigned_to_info',
            'due_date', 'completed_date',
            'verified_by', 'verified_by_info',
            'approval_required', 'approval_status', 'approval_status_display',
            'approved_by', 'approved_by_info', 'approved_at',
            'allow_self_verification',
            'part', 'step', 'work_order',
            'part_erp_id', 'step_name', 'work_order_erp_id',
            'quality_reports', 'dispositions', 'ncrs', 'ncr_refs', 'affected_part_ids',
            'tasks', 'rca_records', 'verifications',
            'completion_percentage', 'is_overdue', 'blocking_items', 'plan_refusal',
            'work_order_ids',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = (
            'capa_number', 'status', 'status_display', 'completed_date',
            'approval_required', 'approval_status', 'approved_by', 'approved_at', 'approval_status_display',
            'completion_percentage', 'is_overdue', 'blocking_items', 'work_order_ids',
            'affected_part_ids', 'ncr_refs',
            'created_at', 'updated_at', 'archived'
        )

    def _affected_parts(self, obj):
        """The parts the CAPA acts on: its NCRs' members, plus any part linked directly
        (its own part, a linked disposition's or report's)."""
        from Tracker.models import Parts
        # Off the prefetched links (CAPAViewSet), not a query per NCR.
        ids = set()
        for ncr in obj.ncrs.all():
            ids |= {d.part_id for d in ncr.dispositions.all() if not d.archived and d.part_id}
            ids |= {r.part_id for r in ncr.reports.all() if r.part_id}
        if obj.part_id:
            ids.add(obj.part_id)
        ids |= {d.part_id for d in obj.dispositions.all() if d.part_id}
        ids |= {qr.part_id for qr in obj.quality_reports.all() if qr.part_id}
        return Parts.objects.filter(pk__in=ids)  # tenant-safe: .objects auto-scopes

    def _affected_part_rows(self, obj):
        """(part id, work order id) for each affected part, read once per CAPA: the
        part ids and the work order ids both come from it."""
        rows = getattr(obj, '_affected_part_rows', None)
        if rows is None:
            rows = list(self._affected_parts(obj).values_list('pk', 'work_order_id'))
            obj._affected_part_rows = rows
        return rows

    @extend_schema_field(CapaNcrRefSerializer(many=True))
    def get_ncr_refs(self, obj):
        """The NCRs it acts on, by number, for the CAPA page."""
        return [{'id': n.id, 'ncr_number': n.ncr_number, 'state': n.state, 'description': n.description}
                for n in sorted(obj.ncrs.all(), key=lambda n: n.created_at)]

    @extend_schema_field(serializers.ListField(child=serializers.UUIDField()))
    def get_affected_part_ids(self, obj):
        return [str(pk) for pk, _wo in self._affected_part_rows(obj)]

    @extend_schema_field(serializers.ListField(child=serializers.UUIDField()))
    def get_work_order_ids(self, obj):
        """The work orders it touches: its own, and its affected parts'."""
        wo_ids = {wo for _pk, wo in self._affected_part_rows(obj) if wo is not None}
        if obj.work_order_id:
            wo_ids.add(obj.work_order_id)
        return list(wo_ids)

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_initiated_by_info(self, obj):
        if obj.initiated_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.initiated_by).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_assigned_to_info(self, obj):
        if obj.assigned_to:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.assigned_to).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_verified_by_info(self, obj):
        if obj.verified_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.verified_by).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_approved_by_info(self, obj):
        if obj.approved_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.approved_by).data
        return None

    @extend_schema_field(serializers.FloatField())
    def get_completion_percentage(self, obj):
        """Get completion percentage from model method"""
        return obj.calculate_completion_percentage()

    @extend_schema_field(serializers.BooleanField())
    def get_is_overdue(self, obj):
        """Check if CAPA is overdue"""
        return obj.is_overdue()

    @extend_schema_field(serializers.ListField())
    def get_blocking_items(self, obj):
        """Get list of blocking items preventing closure"""
        return obj.get_blocking_items()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_plan_refusal(self, obj):
        from Tracker.services.qms.capa import capa_plan_refusal
        return capa_plan_refusal(obj)

    @extend_schema_field(serializers.CharField())
    def get_status(self, obj):
        """Return computed status from model property"""
        return obj.computed_status

    @extend_schema_field(serializers.CharField())
    def get_status_display(self, obj):
        """Return display name for computed status"""
        from Tracker.models.qms import CapaStatus
        status_displays = dict(CapaStatus.choices)
        return status_displays.get(obj.computed_status, obj.computed_status)


class StepOverrideSerializer(SecureModelMixin):
    """Serializer for step override requests."""
    from Tracker.models import StepOverride

    block_type_display = serializers.CharField(source='get_block_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    requested_by_info = serializers.SerializerMethodField()
    approved_by_info = serializers.SerializerMethodField()
    step_execution_info = serializers.SerializerMethodField()
    is_expired = serializers.SerializerMethodField()

    class Meta:
        from Tracker.models import StepOverride
        model = StepOverride
        fields = (
            'id',
            'step_execution', 'step_execution_info',
            'block_type', 'block_type_display',
            'requested_by', 'requested_by_info',
            'requested_at',
            'reason',
            'approved_by', 'approved_by_info',
            'approved_at',
            'status', 'status_display',
            'expires_at', 'is_expired',
            'used', 'used_at', 'decision_outcome',
            'created_at', 'updated_at', 'archived'
        )
        # Everything that gives an override force is set by the services: who asked
        # (the requester, server-side), and the decision — status, approver, expiry,
        # use. Writable, a POST could create an APPROVED override for itself.
        read_only_fields = (
            'requested_by', 'requested_at', 'approved_by', 'approved_at', 'status',
            'expires_at', 'used', 'used_at', 'decision_outcome',
            'created_at', 'updated_at'
        )

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_requested_by_info(self, obj):
        if obj.requested_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.requested_by).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_approved_by_info(self, obj):
        if obj.approved_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.approved_by).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_step_execution_info(self, obj):
        from Tracker.services.mes.step_override import routes_on_evidence
        if obj.step_execution:
            return {
                'id': str(obj.step_execution.id),
                'part_id': str(obj.step_execution.part_id) if obj.step_execution.part_id else None,
                'part_erp_id': obj.step_execution.part.ERP_id if obj.step_execution.part else None,
                'step_name': obj.step_execution.step.name if obj.step_execution.step else None,
                'status': obj.step_execution.status,
                # A decision on an inspection: approving a bypass asks for the route.
                'routes_on_evidence': routes_on_evidence(obj.step_execution.step),
            }
        return None

    @extend_schema_field(serializers.BooleanField())
    def get_is_expired(self, obj):
        """Check if override has expired."""
        from django.utils import timezone
        if not obj.expires_at:
            return False
        return obj.expires_at < timezone.now()


class FPIRecordSerializer(SecureModelMixin):
    """Serializer for First Piece Inspection records."""
    from Tracker.models import FPIRecord

    status_display = serializers.CharField(source='get_status_display', read_only=True)
    # Explicit so the schema carries allow_blank: the model field is blank=True
    # ("" = undecided, PENDING records) — without this the generated client's
    # strict enum rejects every pending FPI at runtime.
    result = serializers.ChoiceField(
        choices=FPIRecord._meta.get_field('result').choices,
        allow_blank=True, read_only=True,
    )
    result_display = serializers.CharField(source='get_result_display', read_only=True)
    work_order_info = serializers.SerializerMethodField()
    step_info = serializers.SerializerMethodField()
    part_type_info = serializers.SerializerMethodField()
    designated_part_info = serializers.SerializerMethodField()
    first_piece_readings = serializers.SerializerMethodField()
    first_piece_signer_ids = serializers.SerializerMethodField()
    inspected_by_info = serializers.SerializerMethodField()
    performed_by_info = serializers.SerializerMethodField()
    waived_by_info = serializers.SerializerMethodField()
    acknowledged_by_info = serializers.SerializerMethodField()
    equipment_info = serializers.SerializerMethodField()
    shift_info = serializers.SerializerMethodField()
    # Whether the co-signer's drawing was kept — a flag rather than the image, which
    # would put a base64 PNG in every list row.
    has_signature = serializers.SerializerMethodField()
    # The parts the first piece is made of (the first N started in its context), and
    # which of them a FAIL verdict named.
    first_piece_parts_info = serializers.SerializerMethodField()
    failed_parts_info = serializers.SerializerMethodField()

    @extend_schema_field(inline_serializer(name='FPIRecordPieceInfo', many=True, fields={
        'id': serializers.UUIDField(), 'label': serializers.CharField()}))
    def get_first_piece_parts_info(self, obj):
        from Tracker.models import Parts
        from Tracker.services.qms.first_piece import first_piece_part_ids
        return [{'id': p.id, 'label': p.ERP_id} for p in
                Parts.objects.filter(id__in=first_piece_part_ids(obj)).order_by('ERP_id')]  # tenant-safe: .objects auto-scopes

    @extend_schema_field(inline_serializer(name='FPIRecordFailedPieceInfo', many=True, fields={
        'id': serializers.UUIDField(), 'label': serializers.CharField()}))
    def get_failed_parts_info(self, obj):
        return [{'id': p.id, 'label': p.ERP_id} for p in obj.failed_parts.order_by('ERP_id')]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # What an FPI is OF is fixed once it exists: re-pointing a passed FPI at
        # another work order, step, machine, shift or part would move its buy-off
        # onto work it never covered.
        if self.instance is not None:
            for name in ('work_order', 'step', 'part_type', 'designated_part', 'equipment', 'shift', 'shift_date'):
                self.fields[name].read_only = True

    @extend_schema_field(serializers.BooleanField())
    def get_has_signature(self, obj):
        return bool(obj.signature_data)

    class Meta:
        from Tracker.models import FPIRecord
        model = FPIRecord
        fields = (
            'id',
            'work_order', 'work_order_info',
            'step', 'step_info',
            'part_type', 'part_type_info',
            'designated_part', 'designated_part_info', 'first_piece_readings', 'first_piece_signer_ids',
            'first_piece_parts_info', 'failed_parts_info',
            'equipment', 'equipment_info',
            'shift', 'shift_info', 'shift_date',
            'status', 'status_display',
            'result', 'result_display',
            'inspected_by', 'inspected_by_info',
            'inspected_at',
            'performed_by', 'performed_by_info', 'has_signature',
            'waived', 'waived_by', 'waived_by_info',
            'waive_reason',
            'acknowledged_by', 'acknowledged_by_info', 'acknowledged_at',
            'quality_report', 'notes',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = (
            'status', 'result', 'inspected_by', 'inspected_at', 'performed_by', 'notes',
            'waived', 'waived_by', 'waive_reason',
            'acknowledged_by', 'acknowledged_at',
            'quality_report',
            'created_at', 'updated_at'
        )

    # These were DictField, which generates a bare `{}` -- so the generated
    # client typed every `*_info` as an empty object and consumers had to
    # double-cast the whole response to read `.name` off one. The shapes are
    # fixed and known right here, so declare them.
    @extend_schema_field(
        inline_serializer(
            name='FPIRecordWorkOrderInfo',
            fields={
                'id': serializers.CharField(),
                'erp_id': serializers.CharField(allow_null=True),
                'status': serializers.CharField(allow_null=True),
            },
            allow_null=True,
        )
    )
    def get_work_order_info(self, obj):
        if obj.work_order:
            return {
                'id': str(obj.work_order.id),
                'erp_id': obj.work_order.ERP_id,
                'status': obj.work_order.workorder_status,
            }
        return None

    @extend_schema_field(
        inline_serializer(
            name='FPIRecordStepInfo',
            fields={
                'id': serializers.CharField(),
                'name': serializers.CharField(allow_null=True),
                'qa_signoff_assurance': serializers.CharField(),
            },
            allow_null=True,
        )
    )
    def get_step_info(self, obj):
        if obj.step:
            return {
                'id': str(obj.step.id),
                'name': obj.step.name,
                # The buy-off is this step's QA release, so the dialog needs the
                # author's assurance to ask for a password where one is required.
                'qa_signoff_assurance': obj.step.first_piece_assurance,
            }
        return None

    @extend_schema_field(
        inline_serializer(
            name='FPIRecordPartTypeInfo',
            fields={
                'id': serializers.CharField(),
                'name': serializers.CharField(allow_null=True),
            },
            allow_null=True,
        )
    )
    def get_part_type_info(self, obj):
        if obj.part_type:
            return {
                'id': str(obj.part_type.id),
                'name': obj.part_type.name,
            }
        return None

    @extend_schema_field(serializers.ListField(child=serializers.IntegerField()))
    def get_first_piece_signer_ids(self, obj):
        """Who signed the first piece's substeps — they can't buy it off."""
        from Tracker.services.qms.fpi import first_piece_signer_ids
        return first_piece_signer_ids(obj)

    @extend_schema_field(inline_serializer('FpiReading', many=True, fields={
        'id': serializers.UUIDField(),
        # Which piece of the first piece the reading was taken on.
        'part_id': serializers.UUIDField(allow_null=True),
        'part_label': serializers.CharField(),
        'label': serializers.CharField(),
        'value': serializers.CharField(allow_null=True),
        'unit': serializers.CharField(),
        'nominal': serializers.CharField(allow_null=True),
        'lower_limit': serializers.CharField(allow_null=True),
        'upper_limit': serializers.CharField(allow_null=True),
        'within_spec': serializers.BooleanField(allow_null=True),
        'recorded_by_name': serializers.CharField(),
        'recorded_at': serializers.DateTimeField(),
    }))
    def get_first_piece_readings(self, obj):
        """What the buy-off attests to: the first piece's readings at this step."""
        from Tracker.services.qms.fpi import first_piece_readings
        return first_piece_readings(obj)

    @extend_schema_field(
        inline_serializer(
            name='FPIRecordDesignatedPartInfo',
            fields={
                'id': serializers.CharField(),
                'erp_id': serializers.CharField(allow_null=True),
            },
            allow_null=True,
        )
    )
    def get_designated_part_info(self, obj):
        if obj.designated_part:
            return {
                'id': str(obj.designated_part.id),
                'erp_id': obj.designated_part.ERP_id,
            }
        return None

    # These four already return UserSelectSerializer output, so name it
    # rather than flattening it to an untyped dict.
    @extend_schema_field(UserSelectSerializer(allow_null=True))
    def get_inspected_by_info(self, obj):
        if obj.inspected_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.inspected_by).data
        return None

    @extend_schema_field(UserSelectSerializer(allow_null=True))
    def get_performed_by_info(self, obj):
        if obj.performed_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.performed_by).data
        return None

    @extend_schema_field(UserSelectSerializer(allow_null=True))
    def get_waived_by_info(self, obj):
        if obj.waived_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.waived_by).data
        return None

    @extend_schema_field(UserSelectSerializer(allow_null=True))
    def get_acknowledged_by_info(self, obj):
        if obj.acknowledged_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.acknowledged_by).data
        return None

    @extend_schema_field(
        inline_serializer(
            name='FPIRecordEquipmentInfo',
            fields={
                'id': serializers.CharField(),
                'name': serializers.CharField(allow_null=True),
            },
            allow_null=True,
        )
    )
    def get_equipment_info(self, obj):
        if obj.equipment:
            return {
                'id': str(obj.equipment.id),
                'name': obj.equipment.name,
            }
        return None

    @extend_schema_field(
        inline_serializer(
            name='FPIRecordShiftInfo',
            fields={
                'id': serializers.CharField(),
                'name': serializers.CharField(),
                'code': serializers.CharField(),
            },
            allow_null=True,
        )
    )
    def get_shift_info(self, obj):
        if obj.shift:
            return {'id': str(obj.shift.id), 'name': obj.shift.name, 'code': obj.shift.code}
        return None


class StepExecutionMeasurementSerializer(SecureModelMixin):
    """Serializer for step execution measurements."""
    from Tracker.models import StepExecutionMeasurement

    step_execution_info = serializers.SerializerMethodField()
    measurement_definition_info = serializers.SerializerMethodField()
    recorded_by_info = serializers.SerializerMethodField()
    equipment_info = serializers.SerializerMethodField()
    spec_status = serializers.SerializerMethodField()

    class Meta:
        from Tracker.models import StepExecutionMeasurement
        model = StepExecutionMeasurement
        fields = (
            'id',
            'step_execution', 'step_execution_info',
            'batch_execution',  # set instead of step_execution for BATCH-scope readings
            'measurement_definition', 'measurement_definition_info',
            'value', 'string_value',
            'is_within_spec', 'spec_status',
            'recorded_by', 'recorded_by_info',
            'recorded_at',
            'equipment', 'equipment_info',
            # DWI — when this measurement was captured from a substep MeasurementInput
            'substep',
            'created_at', 'updated_at', 'archived'
        )
        read_only_fields = ('is_within_spec', 'recorded_at', 'created_at', 'updated_at')

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_step_execution_info(self, obj):
        if obj.step_execution:
            return {
                'id': str(obj.step_execution.id),
                'part_id': str(obj.step_execution.part_id) if obj.step_execution.part_id else None,
                'part_erp_id': obj.step_execution.part.ERP_id if obj.step_execution.part else None,
                'step_name': obj.step_execution.step.name if obj.step_execution.step else None,
                'status': obj.step_execution.status,
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_measurement_definition_info(self, obj):
        if obj.measurement_definition:
            defn = obj.measurement_definition
            return {
                'id': str(defn.id),
                'label': defn.label,
                'type': defn.type,
                'unit': defn.unit,
                'nominal': float(defn.nominal) if defn.nominal else None,
                'upper_tol': float(defn.upper_tol) if defn.upper_tol else None,
                'lower_tol': float(defn.lower_tol) if defn.lower_tol else None,
                'required': defn.required,
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_recorded_by_info(self, obj):
        if obj.recorded_by:
            from .core import UserSelectSerializer
            return UserSelectSerializer(obj.recorded_by).data
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_equipment_info(self, obj):
        if obj.equipment:
            return {
                'id': str(obj.equipment.id),
                'name': obj.equipment.name,
            }
        return None

    @extend_schema_field(serializers.CharField())
    def get_spec_status(self, obj):
        """Human-readable spec status."""
        if obj.is_within_spec is None:
            return 'N/A'
        return 'PASS' if obj.is_within_spec else 'FAIL'

    def create(self, validated_data):
        """Set recorded_by from request context."""
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            validated_data['recorded_by'] = request.user
        return super().create(validated_data)


class StepExecutionMeasurementWriteSerializer(serializers.Serializer):
    """Lightweight serializer for recording measurements."""
    measurement_definition = serializers.UUIDField()
    value = serializers.DecimalField(max_digits=12, decimal_places=4, required=False, allow_null=True)
    string_value = serializers.CharField(max_length=100, required=False, allow_blank=True)
    equipment = serializers.UUIDField(required=False, allow_null=True)


class BulkMeasurementSerializer(serializers.Serializer):
    """Serializer for recording multiple measurements at once."""
    step_execution = serializers.UUIDField()
    measurements = StepExecutionMeasurementWriteSerializer(many=True)


# ===== RECEIVING INSPECTION (purchased material, Flow A) =====

class ReceivingMeasurementInputSerializer(serializers.Serializer):
    """One measurement captured during receiving inspection."""
    definition = serializers.UUIDField()
    value_numeric = serializers.FloatField(required=False, allow_null=True)
    value_pass_fail = serializers.ChoiceField(
        choices=[('PASS', 'Pass'), ('FAIL', 'Fail')], required=False, allow_null=True)


class RecordInspectionRequestSerializer(serializers.Serializer):
    """Request body for recording receiving-inspection measurement results."""
    measurements = ReceivingMeasurementInputSerializer(many=True)


class ReceivingSampleUnitSerializer(serializers.Serializer):
    """One sampled unit's measurements within an acceptance-sampling inspection."""
    sample_number = serializers.IntegerField(min_value=1)
    measurements = ReceivingMeasurementInputSerializer(many=True)


class RecordUnitsRequestSerializer(serializers.Serializer):
    """Request body for recording per-unit measurements across the sample."""
    units = ReceivingSampleUnitSerializer(many=True)


class RecordBulkRequestSerializer(serializers.Serializer):
    """Request body for bulk/attribute capture: defectives found across the sample."""
    defectives_found = serializers.IntegerField(min_value=0)


class ReceivingCharacteristicSerializer(serializers.Serializer):
    """A measurement definition to capture during receiving inspection."""
    id = serializers.UUIDField()
    label = serializers.CharField()
    unit = serializers.CharField(allow_blank=True)
    type = serializers.CharField()
    nominal = serializers.FloatField(allow_null=True)
    upper_tol = serializers.FloatField(allow_null=True)
    lower_tol = serializers.FloatField(allow_null=True)


class SamplePlanResponseSerializer(serializers.Serializer):
    """Response: the acceptance_sampling.SamplePlan DTO + the RECEIVING step's characteristics,
    plus the routing info the UI needs to launch a DWI run (step id, whether the step has
    substeps, and the open StepExecution for this lot if one exists)."""
    sample_size = serializers.IntegerField()
    accept_number = serializers.IntegerField()
    reject_number = serializers.IntegerField()
    strategy = serializers.CharField()
    inspection_level = serializers.CharField()
    severity = serializers.CharField()
    # Z1.9 variables: blank/null for attribute (C0/Z14) plans.
    method = serializers.CharField(allow_blank=True, required=False)
    k = serializers.FloatField(allow_null=True, required=False)
    variables_characteristic_id = serializers.UUIDField(allow_null=True, required=False)
    characteristics = ReceivingCharacteristicSerializer(many=True)
    step_id = serializers.UUIDField(allow_null=True)
    has_substeps = serializers.BooleanField()
    step_execution_id = serializers.UUIDField(allow_null=True)
    # The open inspection's verdict so far — PENDING while the sample is unfinished,
    # when Accept needs a reason and an approval — and the request waiting, if one is.
    report_id = serializers.UUIDField(allow_null=True, required=False)
    report_status = serializers.CharField(allow_null=True, required=False)
    accept_incomplete_pending = serializers.CharField(
        allow_null=True, required=False,
        help_text="Approval number of the request to accept this lot unfinished, while it waits.")
    recorded_defects = serializers.ListField(
        child=serializers.CharField(), required=False,
        help_text="Defects recorded on the open inspection. Any one makes the sample at "
                  "least one defective, whatever the readings say.")


class IncomingInspectionRowSerializer(serializers.Serializer):
    """One row of the unified incoming-inspection worklist — a purchased MaterialLot
    or an OutsideProcessShipment, normalized to a shared shape (SAP QM QA32-style,
    `source` = the inspection-lot origin). See services.qms.incoming_inspection."""
    source = serializers.ChoiceField(choices=["PURCHASED_LOT", "OUTSIDE_PROCESS"])
    id = serializers.UUIDField()
    reference = serializers.CharField(allow_blank=True)
    item = serializers.CharField(allow_blank=True)
    supplier = serializers.CharField(allow_blank=True)
    quantity = serializers.FloatField(allow_null=True)
    status = serializers.CharField()
    status_display = serializers.CharField()
    received_at = serializers.CharField(allow_null=True)
    step_id = serializers.UUIDField(allow_null=True)


class InspectionInboxSeveritySerializer(serializers.Serializer):
    """The severity badge on a receiving inbox row (see SamplingSeverityStateSerializer
    for the full read model)."""
    severity = serializers.ChoiceField(choices=["NORMAL", "TIGHTENED", "REDUCED"])
    severity_since = serializers.CharField(allow_null=True)
    discontinued = serializers.BooleanField()
    rejects_in_window = serializers.IntegerField()
    next_severity_on_accepts = serializers.CharField()
    accepts_needed = serializers.IntegerField(allow_null=True)


# Named for ENUM_NAME_OVERRIDES — a bare "type" field otherwise collides with
# MeasurementDefinition.type and renames the long-exported TypeEnum.
INSPECTION_INBOX_TYPES = ["fpi", "qa_signoff", "receiving", "outside_process", "in_process"]


class InspectionInboxRowSerializer(serializers.Serializer):
    """One row of the inspector's task inbox — flat across every inspection
    source, never grouped by work order. See services.qms.inspection_inbox."""
    type = serializers.ChoiceField(choices=INSPECTION_INBOX_TYPES)
    subject_kind = serializers.ChoiceField(choices=["fpi_record", "material_lot", "shipment", "operation"])
    id = serializers.CharField()
    title = serializers.CharField(allow_blank=True)
    detail = serializers.CharField(allow_blank=True)
    wo = serializers.CharField(allow_null=True)
    quantity = serializers.FloatField(allow_null=True)
    age_hours = serializers.FloatField(allow_null=True)
    due_tone = serializers.ChoiceField(choices=["red", "orange", "green", "gray"])
    due_label = serializers.CharField(allow_blank=True)
    plan = serializers.CharField(allow_null=True)
    severity = InspectionInboxSeveritySerializer(allow_null=True)
    resume = serializers.CharField(allow_null=True)
    blocked_reason = serializers.CharField(allow_null=True)
    assurance = serializers.CharField(
        allow_null=True,
        help_text="QA sign-off rows only: how the step's author asked it to be "
                  "signed (NONE / PASSWORD), so the surface can ask for a password "
                  "up front rather than discovering it by refusal. Null elsewhere.")


class PendingQaSignoffSerializer(serializers.Serializer):
    """A QA-gated step on a work order whose submitted work waits for a sign-off."""
    work_order_id = serializers.UUIDField()
    work_order = serializers.CharField()
    step_id = serializers.UUIDField()
    step = serializers.CharField()
    units = serializers.IntegerField()
    oldest_entered_at = serializers.DateTimeField(allow_null=True)
    assurance = serializers.CharField(
        help_text="How the author asked this step to be signed: NONE (under the "
                  "signer's login) or PASSWORD (they re-enter their own). The "
                  "sign-off surface asks for a password only when it is PASSWORD.")


class SignOffStepRequestSerializer(serializers.Serializer):
    work_order = serializers.UUIDField()
    step = serializers.UUIDField()
    password = serializers.CharField(
        write_only=True, required=False, allow_blank=True, style={'input_type': 'password'},
        help_text="The signer's own password. Required when the step's author set its "
                  "assurance to signature + password; ignored otherwise.")


class SignOffStepResultSerializer(serializers.Serializer):
    status = serializers.CharField(help_text="Advancement after the sign-off: advanced / blocked / ...")
    parts_advanced = serializers.IntegerField()


class MaterialLotBulkRowSerializer(serializers.Serializer):
    """One row of a bulk lot-receive (paste-grid)."""
    lot_number = serializers.CharField(
        max_length=100, required=False, allow_blank=True,
        help_text="Ours. Blank: one is assigned (LOT-<year>-00001). The supplier's number "
                  "goes in supplier_lot_number.")
    received_date = serializers.DateField()
    material_type = TenantScopedPrimaryKeyRelatedField(
        queryset=PartTypes.unscoped.all(), required=False, allow_null=True)
    material_description = serializers.CharField(max_length=200, required=False, allow_blank=True)
    supplier = TenantScopedPrimaryKeyRelatedField(
        queryset=Companies.unscoped.all(), required=False, allow_null=True)
    supplier_lot_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    erp_po_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    promised_date = serializers.DateField(required=False, allow_null=True)
    quantity = serializers.DecimalField(max_digits=12, decimal_places=4)
    unit_of_measure = serializers.CharField(max_length=20, required=False, allow_blank=True)
    manufacture_date = serializers.DateField(required=False, allow_null=True)
    expiration_date = serializers.DateField(required=False, allow_null=True)
    location = serializers.UUIDField(
        required=False, allow_null=True,
        help_text="A StorageLocation id. Omitted, the lot goes to the receiving dock.")


class MaterialLotBulkCreateSerializer(serializers.Serializer):
    """Bulk lot-receive payload for the paste-grid screen."""
    lots = MaterialLotBulkRowSerializer(many=True)
