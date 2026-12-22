"""
BOM aggregate services.

Versioning operation for the BOM (Bill of Materials) model. Model method
delegates here so status-gate checks and child-row copy live in one place.
"""
from __future__ import annotations

from dataclasses import dataclass

from Tracker.models import BOM, BOMLine


# ── What a BUY line points at ────────────────────────────────────────────────
# A purchased component is EITHER a raw Material (consumables and stock that are
# never parts) OR a buyable PartType (`can_buy` — a part we normally make but are
# sourcing outside, or simply buy). Both are procured and both are stocked as
# MaterialLot rows; they differ only in which column the lot hangs off:
# `MaterialLot.material` vs `MaterialLot.material_type`.
#
# Keeping the two apart matters because only the PartType side carries the quality
# apparatus — receiving-inspection plans, supplier qualification, part approval,
# life limits are all keyed to PartTypes. Routing a purchased *part* through a raw
# Material is what makes it dock-to-stock with no gate.

@dataclass(frozen=True)
class BuyItem:
    """The purchased subject of a BUY line, normalized across both kinds."""
    kind: str               # 'MATERIAL' | 'PART_TYPE'
    id: object
    name: str
    lead_time_days: int | None
    safety_stock: float
    #: MaterialLot column this item's stock hangs off — 'material' or 'material_type'.
    lot_field: str
    #: What a buyer keys into the ERP: a material's part number, a part type's ERP id.
    part_number: str = ""
    unit_of_measure: str = "EA"
    preferred_supplier_id: object = None

    @property
    def key(self):
        """Stable identity for dicts that mix both kinds. A Material and a PartType
        can never share a row, but they can share a uuid space, so the kind is part
        of the key."""
        return (self.kind, self.id)


def buy_line_item(line) -> BuyItem | None:
    """Resolve what a BUY line is asking us to purchase, or None when the line isn't
    a usable BUY line (MAKE, or a BUY line with no component set).

    Works on a BOMLine instance. `select_related('material', 'component_type')` on the
    caller's queryset keeps this free of extra queries.
    """
    if line.source != 'BUY':
        return None
    if line.material_id is not None:
        mat = line.material
        return BuyItem(
            kind='MATERIAL', id=line.material_id, name=mat.name,
            lead_time_days=mat.purchase_lead_time_days,
            safety_stock=float(mat.safety_stock or 0),
            lot_field='material',
            part_number=mat.part_number or "",
            unit_of_measure=mat.unit_of_measure or "EA",
            preferred_supplier_id=mat.preferred_supplier_id,
        )
    if line.component_type_id is not None:
        pt = line.component_type
        # A part flagged make-only on a BUY line is an authoring mistake, not a
        # purchase instruction — surfacing it as buyable would quietly put a part we
        # can't actually source into the sourcing report.
        if not getattr(pt, 'can_buy', False):
            return None
        return BuyItem(
            kind='PART_TYPE', id=line.component_type_id, name=pt.name,
            lead_time_days=getattr(pt, 'purchase_lead_time_days', None),
            safety_stock=float(pt.safety_stock or 0),
            lot_field='material_type',
            part_number=pt.ERP_id or "",
            preferred_supplier_id=getattr(pt, 'preferred_supplier_id', None),
        )
    return None


def buy_item_from_values(row) -> tuple | None:
    """`buy_line_item`'s key for a BOMLine `.values()` row (the scheduling material
    gate reads dicts, not model instances). Returns (kind, id) or None.

    The `.values()` call must select `material_id`, `component_type_id`,
    `component_type__can_buy` and `source`.
    """
    if row.get('source') != 'BUY':
        return None
    if row.get('material_id') is not None:
        return ('MATERIAL', row['material_id'])
    if row.get('component_type_id') is not None and row.get('component_type__can_buy'):
        return ('PART_TYPE', row['component_type_id'])
    return None


def release_bom(bom: BOM, user) -> BOM:
    """Release a DRAFT BOM for production, and obsolete the one it supersedes: every other
    RELEASED BOM of the same part type and type. Releasing left the predecessor RELEASED,
    so two BOMs read as in force and the panel showed the superseded one (batch 61, 7).
    Raises ValueError for a BOM that isn't a draft."""
    from django.db import transaction
    from django.utils import timezone
    from Tracker.services.core.clock import tenant_today

    if bom.status != 'DRAFT':
        raise ValueError('Only draft BOMs can be released')
    today = tenant_today(bom.tenant)
    with transaction.atomic():
        for old in (BOM.objects.in_force(bom.bom_type)  # tenant-safe: .objects auto-scopes; same part type
                    .filter(part_type_id=bom.part_type_id).exclude(pk=bom.pk)):
            old.status = 'OBSOLETE'
            old.obsolete_date = today
            old.save(update_fields=['status', 'obsolete_date', 'updated_at'])
        bom.status = 'RELEASED'
        bom.effective_date = today
        bom.approved_by = user
        bom.approved_at = timezone.now()
        bom.save()
    return bom


def discard_bom(bom: BOM) -> None:
    """Delete (archive) a BOM. A discarded draft revision hands "current" back to the
    version it was made from: making the draft flipped that one non-current, and left so,
    the part type read as having no BOM (active_current) while its released one stood."""
    from django.db import transaction
    with transaction.atomic():
        hand_back = bom.status == 'DRAFT' and bom.is_current_version and bom.previous_version_id
        if hand_back:
            # Not current first: the predecessor often has the same revision, and only one
            # current BOM may hold it (bom_tenant_parttype_rev_type_uniq).
            bom.is_current_version = False
        bom.delete()
        if hand_back:
            BOM.objects.filter(  # tenant-safe: the draft's own predecessor
                pk=bom.previous_version_id, archived=False).update(is_current_version=True)


def create_new_bom_version(
    bom: BOM,
    *,
    user,
    change_description: str,
    **field_updates,
) -> BOM:
    """Create a new version of a RELEASED or OBSOLETE BOM.

    New version starts in DRAFT with approved_at/approved_by cleared.
    Scalar fields, tenant, part_type, bom_type, description, revision,
    and effective/obsolete dates carry forward via the base scalar-copy
    mechanism. BOMLine rows are copied to the new BOM (same component_type
    FK — PartTypes are independently versioned and historically pinned; we
    carry the reference forward, not a clone).

    BOM has no GenericRelation Documents, so no document copy is performed.

    The `revision_created` signal fires via the base
    `SecureModel.create_new_version` call.

    Args:
        bom: The current version to revise.
        user: User triggering the revision (forwarded to signal).
        change_description: Required human narrative of what changed
            and why. ISO 9001 4.4 / AIAG PPAP #3 / IATF 16949 8.5.6.1
            compliance.
        **field_updates: Optional field overrides for the new DRAFT.

    Raises:
        ValueError: change_description blank; status not RELEASED/OBSOLETE;
            a DRAFT successor already exists; base-inherited (not current,
            archived).
    """
    from django.db import transaction

    if not change_description or not change_description.strip():
        raise ValueError(
            "change_description is required when creating a new BOM "
            "version (ISO 9001 4.4 / AIAG PPAP #3 / IATF 16949 8.5.6.1 "
            "audit trail)."
        )

    # Status gate: RELEASED maps to APPROVED semantics; OBSOLETE maps to
    # DEPRECATED semantics. DRAFT is edited in place — a new version from
    # DRAFT would break the linear history chain.
    if bom.status not in ('RELEASED', 'OBSOLETE'):
        raise ValueError(
            f"Cannot create a new version from a BOM in status "
            f"{bom.status!r}. Only RELEASED or OBSOLETE BOMs can be "
            f"revised; DRAFT is edited in place."
        )

    # tenant-safe: previous_version FK constrains to BOMs in the same tenant
    # as `bom` (versioning chains never cross tenants).
    existing_draft = BOM.all_tenants.filter(
        previous_version=bom,
        status='DRAFT',
        archived=False,   # a discarded draft is gone; it doesn't block the next one
    ).first()
    if existing_draft:
        raise ValueError(
            f"A draft revision (v{existing_draft.version}) already exists "
            f"for this BOM. Complete or discard it before creating "
            f"another revision."
        )

    with transaction.atomic():
        # Base handles: row lock, current-version guard, archived guard,
        # scalar field copy (tenant, part_type, revision, bom_type,
        # description, effective_date, obsolete_date), version increment,
        # previous_version link, flipping old row's is_current_version,
        # and firing the revision_created signal post-commit.
        new_version = super(BOM, bom).create_new_version(
            user=user,
            change_description=change_description,
            # Reset lifecycle state on the new draft.
            status='DRAFT',
            approved_at=None,
            approved_by=None,
            **field_updates,
        )

        # Live lines only: a deleted line came back live on the new revision (sibling of
        # the life-limit link copy, reman/life hunt 2026-12-09, R2).
        for line in bom.lines.filter(archived=False):
            # tenant-safe: scoped via bom FK (BOM is tenant-scoped)
            BOMLine.objects.create(
                bom=new_version,
                component_type=line.component_type,  # in-house (MAKE)
                material=line.material,              # purchased (BUY)
                source=line.source,
                consumed_at_step=line.consumed_at_step,
                quantity=line.quantity,
                unit_of_measure=line.unit_of_measure,
                find_number=line.find_number,
                reference_designator=line.reference_designator,
                is_optional=line.is_optional,
                # Left out, a new revision silently dropped an optional line's rate:
                # released, it stopped being planned or drawn.
                usage_percent=line.usage_percent,
                allow_harvested=line.allow_harvested,
                notes=line.notes,
                line_number=line.line_number,
            )

    return new_version


def planned_share(line):
    """How much of a BOM line's quantity planning counts as demand, or None to leave it
    out: a required line in full; an optional line at its usage % when one is set (the
    share of units expected to use it), and not at all when it isn't — an optional part
    nobody has said how often is used isn't owed (user ruling 2026-11-24). Works on a
    BOMLine or a `.values()` dict carrying `is_optional` and `usage_percent`."""
    from decimal import Decimal
    get = line.get if isinstance(line, dict) else (lambda k: getattr(line, k, None))
    if not get('is_optional'):
        return Decimal(1)
    pct = get('usage_percent')
    return None if pct is None else Decimal(str(pct)) / Decimal(100)


def line_allows_recovery(line) -> bool:
    """Whether a recovered component may satisfy this BOM line.

    Resolution order, mirroring the outside-process turnaround chain and the fulfilment
    mode: **per-use override → item master → no**.

    Recoverability is a property of the ITEM (`PartTypes.can_recover` — the MRO rotable
    / repairable / expendable classification), not of a line's use of it. A seal kit is
    expendable in every BOM for everyone; asking per line is how the same part ends up
    flagged reusable in one place and not another.

    A RAW-MATERIAL line can never be recovered, whatever the override says. That is the
    bug this replaces: `allow_harvested` used to default True on every line including
    material ones, and `consume_for_step` skips harvest-eligible lines on a reman work
    order — so springs and seals were silently never issued against a reman job.
    """
    if getattr(line, 'component_type_id', None) is None:
        return False
    override = getattr(line, 'allow_harvested', None)
    if override is not None:
        return override
    return bool(getattr(line.component_type, 'can_recover', False))


def values_row_allows_recovery(row) -> bool:
    """`line_allows_recovery` for a `.values()` dict, for the scheduling gate's
    bulk read — same rule, no ORM objects."""
    if not row.get('component_type_id'):
        return False
    override = row.get('allow_harvested')
    if override is not None:
        return override
    return bool(row.get('component_type__can_recover'))


def usable_stock_parts(component_type_id, *, tenant, for_reman: bool):
    """In-stock `Parts` of a component type that a job may actually build with.

    The one place coverage counts finished parts, so the pick sheet, the requirements
    view and BOM explosion cannot disagree about what is on the shelf. Three things
    are on the shelf and NOT available:

    - **Archived rows.** `.objects` scopes by tenant only; it does not hide them.
    - **Parts reserved to a core.** `reserved_for_core` means the part belongs to a
      customer's unit — it is sitting there and it is spoken for.
    - **Recovered parts, for a new build.** Recovered stock is supply for reman
      rebuilds only (decided 2026-09-24): a used serviceable part in a unit sold as
      new is a suspect-unapproved-parts problem under AS9100. Counting it as cover
      for a new build would also stop BOM explosion raising the work order that
      makes the component, leaving the build waiting on a part it may not use.
    """
    qs = _available_parts(tenant).filter(part_type_id=component_type_id)
    if not for_reman:
        qs = qs.filter(harvested_from__isnull=True)
    return qs


def recovered_stock_by_type(tenant) -> dict:
    """Available recovered parts per component type, as `{part_type_id: count}`.

    The pick sheet's view of the recovered pool, built on the same base as
    `usable_stock_parts` so the sheet and the requirements view cannot disagree about
    what is free: archived and core-reserved parts are excluded here too. Whether a
    given row may draw on it is the caller's call — only a reman job, on a line that
    allows recovery.
    """
    from django.db.models import Count
    out = {}
    for row in (_available_parts(tenant).exclude(harvested_from__isnull=True)
                .values('part_type').annotate(q=Count('id'))):
        if row['part_type'] is not None:
            out[row['part_type']] = row['q']
    return out


def _available_parts(tenant):
    """In-stock parts that are not archived and not spoken for by a core — the base
    every finished-part coverage count starts from.

    Not a unit that IS a core, either: an exchange core rebuilt to stock is IN_STOCK
    reman finished goods, and without this it read as ordinary new stock of its part
    type — so a build consuming that type would draw a reman unit as if it were new.
    It has no `harvested_from`, which is how recovered stock is otherwise told apart.
    """
    from Tracker.models import Parts, PartsStatus
    return Parts.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, part_status=PartsStatus.IN_STOCK, archived=False,
        reserved_for_core__isnull=True, core_role__isnull=True,
    )
