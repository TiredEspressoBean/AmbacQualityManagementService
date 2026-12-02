# serializers/dwi.py - Digital Work Instructions Serializers
"""
Serializers for the DWI subsystem.

Phase 1-3 models:
- Substep — the unit of work instruction within a Step
- SubstepCompletion — per-execution completion record
- SubstepResource — equipment / material / PPE references
- SubstepTranslation — localization rows
- SubstepGateCompletion — inline attestation / signature gate records
- SubstepResponse — per-node operator captures (text/choice/photo/etc.)

`body_blocks` is a TipTap document JSON blob — the editor produces it and
the server stores it verbatim. Per architectural decision #18, `node_id`
attributes inside the JSON are UUIDv7 minted client-side. The server
enforces that contract on write (`SubstepSerializer.validate_body_blocks`):
every `node_id` present must be a valid UUID and unique within the document.
That uniqueness is load-bearing — per-node operator captures
(`SubstepResponse` / `SubstepGateCompletion`) are keyed by
`(step_execution, substep, node_id)`, so two nodes sharing an id would
collide and silently drop a capture.
"""
import uuid

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from Tracker.models import (
    Substep,
    SubstepCompletion,
    SubstepResource,
    SubstepTranslation,
    SubstepGateCompletion,
    SubstepResponse,
)
from .core import SecureModelMixin


# A TipTap document, or the empty list the model defaults to before anyone has
# authored a body. Both shapes really do come back, so the schema declares the
# union rather than picking the convenient one -- claiming `object` here would
# make the zod client reject every unauthored substep in the browser.
#
# Undeclared this generated as `unknown`, which is why every consumer reached
# for a *double* cast (`body_blocks as unknown as object`): TS won't narrow
# unknown to object in one step. Thirteen sites did that.
_TIPTAP_NODE_SCHEMA = {"type": "object", "additionalProperties": True}

_TIPTAP_DOC_SCHEMA = {
    "oneOf": [
        {
            "type": "object",
            "properties": {
                "type": {"type": "string"},
                "content": {"type": "array", "items": _TIPTAP_NODE_SCHEMA},
            },
        },
        {"type": "array", "items": _TIPTAP_NODE_SCHEMA},
    ],
}


@extend_schema_field(_TIPTAP_DOC_SCHEMA)
class TipTapDocumentField(serializers.JSONField):
    """JSONField carrying a TipTap document.

    Behaves exactly as the JSONField a ModelSerializer would have built; the
    only difference is that it tells drf-spectacular what is inside. See
    ambac-tracker-ui/src/types/dwi.ts (DwiDocument) for the node vocabulary.
    """


class SubstepSerializer(SecureModelMixin):
    """Substep — the unit of work instruction within a Step.

    The `body_blocks` field is a TipTap document JSON: `{type: 'doc',
    content: [...]}`. Frontend uses the type at
    `ambac-tracker-ui/src/types/dwi.ts` (DwiDocument).
    """

    step_name = serializers.CharField(source='step.name', read_only=True, allow_null=True)
    # Surfaced so the authoring UI can flip to read-only when the parent
    # Process(es) are no longer DRAFT. Backend writes are blocked separately
    # in the viewset; this is the UI hint.
    is_editable = serializers.BooleanField(read_only=True)
    # required=False to match the model's blank=True/default=list -- what
    # ModelSerializer inferred before this field was declared explicitly.
    body_blocks = TipTapDocumentField(required=False)
    # The rule behind `sampling_rule`, so the editor can show it (B7, 2026-10-28).
    sampling_rule_info = serializers.SerializerMethodField()

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_sampling_rule_info(self, obj):
        rule = obj.sampling_rule
        if rule is None:
            return None
        return {'rule_type': rule.rule_type, 'value': rule.value}

    class Meta:
        model = Substep
        fields = (
            'id',
            'step', 'step_name',
            'order',
            'title',
            'body_blocks',
            'is_optional',
            'is_critical',
            'allow_not_applicable',
            'requires_signature',
            'is_inspection_point',
            'once_per_lot',
            'seals_load',
            'expected_duration',
            'scope',
            'sampling_rule',
            'sampling_rule_info',
            'source_library_substep_id',
            'source_library_version',
            'is_editable',
            'created_at', 'updated_at', 'archived',
        )
        # allow_not_applicable: N/A is retired; existing values are shown, not set.
        read_only_fields = ('created_at', 'updated_at', 'is_editable', 'allow_not_applicable')

    def validate_body_blocks(self, value):
        """Enforce decision #18: every `node_id` in the TipTap doc is a valid
        UUID and unique within the document.

        Only capture nodes declare a `node_id` attr, so its presence marks a
        node whose id keys per-execution rows (`SubstepResponse` /
        `SubstepGateCompletion`, unique on `(step_execution, substep,
        node_id)`). A duplicate or malformed id would corrupt or drop a
        capture, so reject it at the authoring boundary.
        """
        seen = set()
        errors = []

        def walk(node):
            if not isinstance(node, dict):
                return
            attrs = node.get('attrs') or {}
            if 'node_id' in attrs:
                node_id = attrs['node_id']
                try:
                    uuid.UUID(str(node_id))
                except (ValueError, AttributeError, TypeError):
                    errors.append(
                        f"node '{node.get('type', '?')}' has an invalid "
                        f"node_id {node_id!r} (must be a UUID)."
                    )
                else:
                    if node_id in seen:
                        errors.append(f"duplicate node_id {node_id!r} in document.")
                    seen.add(node_id)
            for child in node.get('content') or []:
                walk(child)

        # body_blocks is a doc dict `{type:'doc', content:[...]}`; the model
        # default is `[]` (empty / not-yet-authored).
        if isinstance(value, dict):
            walk(value)
        elif isinstance(value, list):
            for node in value:
                walk(node)

        if errors:
            raise serializers.ValidationError(errors)
        return value

    def validate(self, attrs):
        """FPI ⊕ batch mutual exclusion (Decision #12): a first-piece-inspection
        step can't carry BATCH-scope substeps. FPI means "inspect the first piece,
        then run the rest"; a BATCH substep runs the whole lot at once — the two
        are incompatible. Guarded here at the authoring boundary.
        """
        scope = attrs.get('scope')
        if scope is None and self.instance is not None:
            scope = self.instance.scope
        step = attrs.get('step') or (self.instance.step if self.instance else None)
        if scope == 'batch' and step is not None and step.requires_first_piece_inspection:
            raise serializers.ValidationError({
                'scope': "Cannot set BATCH scope on a substep of a first-piece-inspection "
                         "step - FPI and batch are mutually exclusive.",
            })
        # A required reman capture can't go on a step new builds also run (no N/A escape).
        from Tracker.services.dwi.reman_capture_guard import substep_refusal
        body = attrs.get('body_blocks') if 'body_blocks' in attrs else (
            self.instance.body_blocks if self.instance else None)
        optional = attrs.get('is_optional') if 'is_optional' in attrs else (
            self.instance.is_optional if self.instance else False)
        refusal = substep_refusal(step, body, optional=bool(optional))
        if refusal:
            raise serializers.ValidationError({'body_blocks': refusal})
        # A "used?" question goes only where every unit answers it.
        from Tracker.services.mes.optional_usage import substep_refusal as optional_part_refusal
        sampling_rule = attrs.get('sampling_rule') if 'sampling_rule' in attrs else (
            self.instance.sampling_rule_id if self.instance else None)
        once = attrs.get('once_per_lot') if 'once_per_lot' in attrs else (
            self.instance.once_per_lot if self.instance else False)
        refusal = optional_part_refusal(body, optional=bool(optional), scope=scope,
                                        sampled=sampling_rule is not None,
                                        once_per_lot=bool(once))
        if refusal:
            raise serializers.ValidationError({'body_blocks': refusal})
        # The seal point is a batch substep's: it closes the load.
        seals = attrs.get('seals_load') if 'seals_load' in attrs else (
            self.instance.seals_load if self.instance else False)
        if seals and scope != 'batch':
            raise serializers.ValidationError({
                'seals_load': "Only a batch substep can seal the load.",
            })
        return attrs

    def update(self, instance, validated_data):
        """When editing from a PCR DRAFT process (`?process=<uuid>`),
        version the parent Step first so the substep change is isolated
        to that draft. Substeps from `create_new_step_version` carry
        their `identity_id` forward, so we look up the cloned substep
        on the new Step row by identity and apply the update there.

        Without `?process=`, falls back to in-place update for legacy
        substep editors that don't supply context. That path still
        leaks substep changes across all Process versions referencing
        the same parent Step — to fix, callers must supply process.
        """
        process = self._resolve_editing_process()
        if process is None:
            return super().update(instance, validated_data)

        # Check: is the parent Step the canonical version for this
        # process's ProcessStep junction? If not, abort — caller is
        # editing a stale Step row.
        from Tracker.models import ProcessStep
        # tenant-safe: SecureManager auto-scopes the lookup.
        ps = ProcessStep.objects.filter(process=process, step=instance.step).first()
        if ps is None:
            # The substep's parent Step isn't part of this process —
            # fall back to plain update. This shouldn't normally happen.
            return super().update(instance, validated_data)

        # Fork the parent Step into a per-process version. The Step
        # service copies substeps too — find the cloned substep with
        # the same identity_id on the new Step and apply the update to
        # that row.
        from Tracker.services.mes.steps import create_new_step_version
        new_step = create_new_step_version(
            instance.step,
            user=self.context['request'].user if 'request' in self.context else None,
            change_description=(
                f"Substep edit '{instance.title}' on {process.name} "
                f"v{process.version}"
            ),
            process=process,
        )
        # tenant-safe: filtered by identity_id, tenant-scoped via FK chain.
        cloned = Substep.objects.filter(
            step=new_step, identity_id=instance.identity_id,
        ).first()
        if cloned is None:
            # Substep wasn't on the new Step (newly added during the
            # fork itself, or copy gap). Fall back to plain update.
            return super().update(instance, validated_data)
        return super().update(cloned, validated_data)

    def _resolve_editing_process(self):
        """Read `?process=<uuid>` from the request, return the matching
        Process row in the caller's tenant. None when absent or invalid.
        """
        request = self.context.get('request')
        if request is None:
            return None
        process_id = request.query_params.get('process')
        if not process_id:
            return None
        from Tracker.models import Processes
        try:
            # tenant-safe: SecureManager auto-scopes via ContextVar.
            return Processes.objects.get(id=process_id)
        except Processes.DoesNotExist:
            return None


class SubstepResourceSerializer(SecureModelMixin):
    """Equipment / material / PPE references attached to a substep."""

    equipment_type_name = serializers.CharField(
        source='equipment_type.name', read_only=True, allow_null=True,
    )

    class Meta:
        model = SubstepResource
        fields = (
            'id',
            'substep',
            'equipment_type', 'equipment_type_name',
            'quantity', 'notes', 'required',
            'created_at', 'updated_at', 'archived',
        )
        read_only_fields = ('created_at', 'updated_at')


class SubstepTranslationSerializer(SecureModelMixin):
    """Localized title + body for a substep."""

    body_blocks = TipTapDocumentField(required=False)

    class Meta:
        model = SubstepTranslation
        fields = (
            'id',
            'substep',
            'language', 'title', 'body_blocks',
            'created_at', 'updated_at', 'archived',
        )
        read_only_fields = ('created_at', 'updated_at')


class SubstepCompletionSerializer(SecureModelMixin):
    """Per-execution completion record."""

    substep_title = serializers.CharField(source='substep.title', read_only=True, allow_null=True)
    completed_by_name = serializers.SerializerMethodField()
    voided_by_name = serializers.SerializerMethodField()

    class Meta:
        model = SubstepCompletion
        fields = (
            'id',
            # Exactly one of these is set: per-part work binds to a
            # step_execution, shared-cycle work to a batch_execution. A reader
            # that can't see which is which can't tell the reader that voiding
            # this row affects one part or the whole load.
            'step_execution', 'batch_execution',
            'substep', 'substep_title',
            'completed_by', 'completed_by_name',
            'completed_at',
            'marked_not_applicable',
            'notes',
            'signature_data', 'signature_meaning',
            'verified_at', 'verification_method',
            'ip_address',
            # The void state travels with the row. A voided completion is not
            # deleted — it stays in the list as the audit record of work that
            # was retracted — so a reader who can't see these four fields
            # cannot tell a live completion from a retracted one, and the UI
            # would offer "Void" on a row already voided.
            'is_voided', 'voided_at', 'voided_by', 'voided_by_name', 'void_reason',
            'created_at', 'updated_at',
        )
        # The viewset is read-only + `void`, so nothing here is client-written
        # today; these stay declared for the same reason as on
        # SubstepGateCompletionSerializer. Who signed, when, from where, and
        # whether identity was verified are the server's to record
        # (`submit_substep`), never the client's. Voiding goes through the
        # `void` action, gated on `void_substepcompletion`.
        read_only_fields = (
            'completed_by', 'completed_at', 'verified_at', 'verification_method',
            'ip_address', 'created_at', 'updated_at',
            'is_voided', 'voided_at', 'voided_by', 'void_reason',
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_completed_by_name(self, obj) -> str | None:
        if obj.completed_by:
            return obj.completed_by.get_full_name() or obj.completed_by.username
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_voided_by_name(self, obj) -> str | None:
        if obj.voided_by:
            return obj.voided_by.get_full_name() or obj.voided_by.username
        return None


class SubstepGateCompletionSerializer(SecureModelMixin):
    """Per-node attestation / signature gate records."""

    completed_by_name = serializers.SerializerMethodField()

    # The signer's own password, checked at signing for a `signature` block and
    # never stored. `services.dwi.gate_signature.sign_gate` verifies it and derives
    # the verification method; a `confirm` block needs none.
    password = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = SubstepGateCompletion
        fields = (
            'id',
            # Exactly one: a per-part substep signs against its execution, a
            # BATCH-scope one against the load, so a signature block inside a
            # batch substep is signed once for every part in it.
            'step_execution', 'batch_execution', 'substep', 'node_id',
            'completed_by', 'completed_by_name', 'completed_at',
            'signature_data', 'signature_meaning',
            'verified_at', 'verification_method', 'ip_address',
            'password',
            'created_at', 'updated_at',
        )
        # Who signed, from where, and whether identity was verified are the server's
        # to record (SubstepGateCompletionViewSet.perform_create), never the client's:
        # writable, an operator could sign as someone else, backdated, "verified".
        read_only_fields = ('completed_by', 'completed_at', 'verified_at', 'verification_method',
                            'ip_address', 'signature_meaning', 'created_at', 'updated_at')

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_completed_by_name(self, obj) -> str | None:
        if obj.completed_by:
            return obj.completed_by.get_full_name() or obj.completed_by.username
        return None


class SubstepResponseSerializer(SecureModelMixin):
    """Per-node operator capture rows (text / choice / photo / file /
    timer / computed)."""

    responded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = SubstepResponse
        fields = (
            'id',
            'step_execution', 'substep', 'node_id', 'kind',
            'value_text', 'value_document', 'value_json',
            'responded_by', 'responded_by_name', 'responded_at',
            'created_at', 'updated_at',
        )
        read_only_fields = ('responded_at', 'created_at', 'updated_at')

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_responded_by_name(self, obj) -> str | None:
        if obj.responded_by:
            return obj.responded_by.get_full_name() or obj.responded_by.username
        return None


# =============================================================================
# SamplingDecision — read-only exposure for operator runtime
# =============================================================================

class SamplingDecisionSerializer(serializers.ModelSerializer):
    """Append-only sampling decision per (StepExecution, Substep). The
    operator runtime queries `?step_execution=<id>` to discover which
    substeps are SELECTED / DESELECTED / PENDING and grey out the
    sampled-out ones."""

    class Meta:
        from Tracker.models import SamplingDecision
        model = SamplingDecision
        fields = [
            'id', 'step_execution', 'substep', 'outcome',
            'ruleset_version', 'decided_at', 'superseded_by',
        ]
        read_only_fields = fields


# =============================================================================
# BatchExecution — read/list serializer for the seal lifecycle viewset
# =============================================================================

class BatchMembershipChangeSerializer(serializers.Serializer):
    serial = serializers.CharField()
    change = serializers.ChoiceField(choices=['added', 'removed'])
    by = serializers.CharField(allow_blank=True)
    at = serializers.DateTimeField()
    reason = serializers.CharField(allow_blank=True)


class BatchExecutionSerializer(SecureModelMixin):
    """BatchExecution shape for the lifecycle viewset: create (parts named at the
    start), list/retrieve, and the lifecycle actions. No update: a load's parts change
    only through the service (Add parts / remove-part)."""
    membership_changes = serializers.SerializerMethodField()

    @extend_schema_field(BatchMembershipChangeSerializer(many=True))
    def get_membership_changes(self, obj):
        from Tracker.services.dwi.batch_lifecycle import membership_changes
        return BatchMembershipChangeSerializer(membership_changes(obj), many=True).data

    class Meta:
        from Tracker.models import BatchExecution
        model = BatchExecution
        fields = [
            'id', 'work_order', 'step', 'parts', 'started_by',
            'started_at', 'sealed_at', 'completed_at', 'completed_by', 'notes',
            'membership_changes',
        ]
        # started_by is stamped from request.user in the viewset, not sent by
        # the client; sealed/completed timestamps are lifecycle-service-owned.
        read_only_fields = ['id', 'started_by', 'started_at', 'sealed_at', 'completed_at', 'completed_by']


class BatchExecutionStartSerializer(BatchExecutionSerializer):
    """Starting a load, with the optional supervisor sign-in that clears a training /
    revisit / reassignment refusal for its parts (as on Start Work). Declared so the
    generated client keeps the override fields — zod strips undeclared keys.
    Referenced only from `@extend_schema(request=...)`."""
    override_email = serializers.EmailField(required=False, write_only=True)
    override_password = serializers.CharField(required=False, write_only=True)
    override_reason = serializers.CharField(required=False, allow_blank=True, write_only=True)

    class Meta(BatchExecutionSerializer.Meta):
        fields = BatchExecutionSerializer.Meta.fields + [
            'override_email', 'override_password', 'override_reason']
