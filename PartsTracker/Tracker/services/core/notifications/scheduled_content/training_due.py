"""
TrainingDueProvider — who is missing, overdue or expiring on required training.

The register nags; it doesn't deliver courses (user ruling 2026-11-30). Content comes
from `services.training.training_due`, the same calculation as the Training → Due view,
against the requirements that fall on people: a job role's, and all staff's.

Audience:
- "own"      — each recipient gets only their own items; nothing due → no message.
- "everyone" — the full list, grouped by person (a training coordinator's digest).
"""
from __future__ import annotations

from html import escape

from rest_framework import serializers

from .base import RenderedContent, ScheduledContentProvider

DUE_PATH = "/quality/training/due"

AUDIENCE_OWN = "own"
AUDIENCE_EVERYONE = "everyone"


class _TrainingDueParams(serializers.Serializer):
    training_type_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list,
        help_text="Only these trainings (any version's id). Empty = all.")
    include_missing = serializers.BooleanField(
        required=False, default=True, help_text="Required but never done (after any grace period).")
    include_overdue = serializers.BooleanField(
        required=False, default=True, help_text="Done, but it has expired.")
    expiring_within_days = serializers.IntegerField(
        required=False, allow_null=True, default=30, min_value=0,
        help_text="Also list training that expires within this many days. Empty = don't.")
    audience = serializers.ChoiceField(
        choices=[(AUDIENCE_OWN, "Each person their own"), (AUDIENCE_EVERYONE, "Everyone's")],
        required=False, default=AUDIENCE_OWN)

    def validate_training_type_ids(self, value):
        tenant = self.context.get("tenant")
        if tenant is None or not value:
            return value
        from Tracker.models import TrainingType
        found = set(TrainingType.all_tenants.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, id__in=value).values_list("id", flat=True))
        if len(found) != len(set(value)):
            raise serializers.ValidationError("A training type doesn't exist in this tenant.")
        # Stored as each training's CURRENT version — what the editor lists and ticks.
        from Tracker.services.training import training_type_lineage
        tenant_id = getattr(tenant, "pk", tenant)
        lineage = training_type_lineage(tenant_id)
        current = {lineage.get(t, t): t for t in TrainingType.all_tenants.filter(  # tenant-safe: explicit tenant filter
            tenant_id=tenant_id, is_current_version=True).values_list("id", flat=True)}
        return list(dict.fromkeys(current.get(lineage.get(t, t), t) for t in value))


def _line(item, *, with_name: bool) -> str:
    who = f"{item.user_name}: " if with_name else ""
    return f"{who}{item.training_name} — {item.status_text}"


class TrainingDueProvider(ScheduledContentProvider):
    name = "training_due"
    title = "Training due"
    description = ("Required training that is missing, overdue or about to expire — "
                   "each person's own, or everyone's for whoever keeps the register.")
    param_serializer_class = _TrainingDueParams
    # The tenant's own people: never on a personal or customer schedule.
    allowed_scopes = ("tenant",)

    def prepare(self, *, validated_params: dict, tenant) -> dict:
        # One calculation per fire, filtered per recipient below.
        from Tracker.services.training import training_due
        items = training_due(
            tenant,
            training_type_ids=validated_params.get("training_type_ids") or None,
            include_missing=validated_params.get("include_missing", True),
            include_overdue=validated_params.get("include_overdue", True),
            expiring_within_days=validated_params.get("expiring_within_days"),
        )
        return {**validated_params, "_items": items}

    def build_content(self, *, validated_params: dict, tenant, recipient) -> RenderedContent | None:
        if "_items" not in validated_params:
            validated_params = self.prepare(validated_params=validated_params, tenant=tenant)
        own = validated_params.get("audience", AUDIENCE_OWN) == AUDIENCE_OWN
        # Everyone's gaps go only to whoever records training — the same rule as the Due
        # view (walk 2026-12-01): sent to all staff, the rest get their own list.
        # In THIS tenant, explicitly: a schedule fires with no request, and the
        # recipient's home tenant isn't necessarily this one (review 2026-12-01).
        if not own and not (hasattr(recipient, "has_tenant_perm")
                            and recipient.has_tenant_perm("change_trainingrecord", tenant)):
            own = True
        if own and not hasattr(recipient, "job_role_id"):
            return None  # an external contact has no training of ours
        items = validated_params["_items"]
        if own:
            items = [i for i in items if i.user_id == recipient.pk]
        if not items:
            return None

        if own:
            subject = (f"Your training: {items[0].training_name} — {items[0].status_text}"
                       if len(items) == 1 else f"Your training: {len(items)} items need doing")
            lines = [_line(i, with_name=False) for i in items]
            html_items = "".join(f"<li>{escape(_line(i, with_name=False))}</li>" for i in items)
        else:
            people = {i.user_id for i in items}
            subject = (f"Training due: {len(items)} item{'s' if len(items) != 1 else ''} "
                       f"for {len(people)} {'people' if len(people) != 1 else 'person'}")
            lines, html_items, current = [], "", None
            for i in items:  # training_due orders by person
                if i.user_id != current:
                    current = i.user_id
                    lines.append(f"\n{i.user_name}")
                    html_items += f"<li><strong>{escape(i.user_name)}</strong></li>"
                lines.append(f"  {i.training_name} — {i.status_text}")
                html_items += f"<li style=\"margin-left:16px\">{escape(i.training_name)} — {escape(i.status_text)}</li>"

        text = "\n".join(lines).strip() + f"\n\nSee Training → Due in UQMES ({DUE_PATH})."
        html = (f"<ul style=\"padding-left:16px\">{html_items}</ul>"
                f"<p>See Training → Due in UQMES.</p>")
        return RenderedContent(subject=subject, html=html, text=text, action_url=DUE_PATH)
