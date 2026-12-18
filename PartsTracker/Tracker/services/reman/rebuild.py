"""Rebuild slot resolution.

For a torn-down core, answers two questions at once: what goes back into it, and
what has to be done to it. See `Documents/REMAN_REBUILD_LOOP_DESIGN.md` §6.

The shape is **assignment, not netting**. Classical kitting nets quantities because
raw material is fungible; a harvested nozzle is not — it carries its own grade, its
own life and its own provenance, and two of the same part number are not
interchangeable to the customer, to quality or to cost. So a rebuild BOM explodes
into positioned SLOTS of quantity one, and each slot is bound to an identified
individual.

The other half of the shape: a slot's resolution can emit OPERATIONS rather than
demand. "Recondition the nozzle" and "replace the nozzle" resolve the same slot;
one is work, the other is a part. That is why scope and kit are one decision here
rather than two passes.

**This module writes nothing.** It is a proposal, for a screen to render and a
person to curate, and it deliberately has no side effects so it can be called on a
core nobody has committed to rebuilding yet.
"""
from __future__ import annotations

import re

from dataclasses import dataclass, field, replace

# Grades that mean "fit to go back in as-is" versus "fit only after work". There is
# no per-line acceptance criterion yet (the BOM carries `allow_harvested`, a boolean,
# and nothing about grade) — so this is the DEFAULT policy, stated in one place
# rather than scattered, and the thing to replace when slots gain real criteria.
SERVICEABLE_GRADES = ('A', 'B')
RECONDITIONABLE_GRADES = ('C',)

# Resolutions a slot can take. The first two raise a repair or nothing; the last two
# raise demand. The vocabulary lives on the model (`SLOT_RESOLUTION_CHOICES`) because
# `RebuildSlotOverride` stores it — these are names for the same values, not a second
# copy of them.
REUSE = 'REUSE'
RECONDITION = 'RECONDITION'
REPLACE_POOL = 'REPLACE_POOL'
REPLACE_BUY = 'REPLACE_BUY'


@dataclass(frozen=True)
class Candidate:
    """Something that could fill a slot, whatever world it lives in."""
    # 'HARVESTED_THIS_CORE' | 'RESERVED_THIS_CORE' (its own, accepted to stock: a part id)
    # | 'HARVESTED_POOL' | 'PURCHASED'
    kind: str
    id: str
    label: str
    grade: str | None
    detail: str = ''


@dataclass(frozen=True)
class Slot:
    """One position on the rebuild, and what we propose to put in it."""
    position: str
    component_type_id: str
    component_type_name: str
    bom_line_id: str | None
    finding: str               # what teardown found here, in plain words
    resolution: str
    reason: str
    candidates: list = field(default_factory=list)
    # Set when a person overrode the proposal. `proposed_resolution` keeps what the
    # system would have done, because "the planner disagreed" is only legible next to
    # what they disagreed with.
    is_overridden: bool = False
    proposed_resolution: str = ''
    override_id: str = ''
    # Which unpositioned slot of its line (1..N); 0 when positioned. With `position` and
    # the line, it names this one slot — an override is for it alone.
    slot: int = 0
    # A part already fitted into this unit fills the slot (reman round 4, 2): its
    # label. The slot keeps its resolution — the repair it raised stands — but needs no
    # part any more, so demand counts nothing for it.
    filled_by: str = ''
    # The recovered pool part this slot claimed (REPLACE_POOL as proposed): released
    # when the planner overrides the slot away from the pool (reman round 5, 2).
    claimed: str = ''

    @property
    def needs_decision(self) -> bool:
        """Whether a person should look at this row.

        REUSE is the unremarkable outcome — the part came out serviceable and goes
        back. Everything else costs money or time, so the screen opens on those.
        """
        return self.resolution != REUSE


@dataclass(frozen=True)
class RebuildPlan:
    core_id: str
    core_number: str
    fulfilment_mode: str
    bom_revision: str | None
    entry_scope: str | None = None
    slots: list = field(default_factory=list)
    expected_repairs: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    # Every resolved slot, before the kit drops lines consumed at repairs not expected:
    # what raises codes. Routing, asking, approving and the scope read these, so a
    # finding on a slot consumed at a Repair node not yet expected still raises its code
    # (reman round 4, 4); the kit (`slots`) is what goes in.
    raising_slots: list = field(default_factory=list)
    # Repair nodes (step ids) this unit isn't expected to reach: lines consumed there are
    # out of the kit and out of demand until the repair is routed (reman round 6, 7).
    unexpected_repair_steps: list = field(default_factory=list)


def _positions_for(core_type, component_type, quantity: int, bom_line=None, used=None) -> list:
    """Position labels for a component on this core type.

    Prefers the teardown BOM's `positions`, which is the neat part: the positions a
    component came OUT of are the positions it goes back INTO, and that list is
    already authored and already validated to match `expected_qty`. Falls back to the
    assembly line's `reference_designator`, then to anonymous ordinals — position is
    optional by design, since high-volume exchange does not care which of four
    identical nozzles goes in which bore.

    `used`: teardown positions earlier lines of this plan took, per component type. A
    BOM that lists one quantity-1 line per designator gives each line its own position
    — every such line read positions[0] (reman round 4, 11) — the next one not yet taken.
    """
    from Tracker.models import DisassemblyBOMLine

    used = used if used is not None else {}
    taken = used.setdefault(str(component_type.id), set())
    line = DisassemblyBOMLine.objects.active_current().filter(  # tenant-safe: .objects auto-scopes to the request tenant
        core_type=core_type, component_type=component_type,
    ).first()
    free = [p for p in (line.positions or []) if p not in taken] if line else []
    if len(free) >= quantity:
        taken.update(free[:quantity])
        return list(free[:quantity])

    # A single `reference_designator` names ONE slot, so it only stands in when the
    # line is quantity 1. Spreading one designator across N slots would label four
    # bores with the same name, which is worse than leaving them unlabelled.
    if quantity == 1 and bom_line is not None and bom_line.reference_designator:
        return [bom_line.reference_designator]

    return [''] * quantity


def _fitted_here(core) -> list:
    """Every part fitted in this unit, once each: (part, its harvested component when it
    came out of THIS unit, else None) — the one lookup of what's fitted, ownership a
    property of each row (reman round 5, 1). Two filters each assumed the other counted
    an own part: one accepted unreserved (an exchange unit's), then fitted back, was in
    neither, and its slot planned a buy."""
    from Tracker.models import AssemblyUsage, HarvestedComponent
    if not core.part_id:
        return []
    parts = [u.component for u in (AssemblyUsage.objects.installed()  # tenant-safe: .objects auto-scopes
                                   .filter(assembly_id=core.part_id, component__isnull=False)
                                   .select_related('component').order_by('installed_at'))]
    sources = {hc.component_part_id: hc for hc in (HarvestedComponent.objects  # tenant-safe: .objects auto-scopes
               .filter(component_part_id__in=[p.pk for p in parts])
               .select_related('component_type', 'component_part'))}
    out = []
    for part in parts:
        hc = sources.get(part.pk)
        own = hc if (hc is not None and hc.core_id == core.id and not hc.is_scrapped
                     and not hc.archived) else None
        out.append((part, own))
    return out


def _harvested_by_position(core, fitted=None):
    """This core's own usable components, keyed by (component_type_id, position)."""
    out = {}
    loose = {}
    # Not one accepted to stock — a part of its own now, offered as stock (pool), never
    # again as the component (reman hunt round 2, 2) — unless that part is reserved to
    # THIS unit and still in stock: a repair-and-return customer's own component, which
    # comes back to them (`_own_candidate` offers the part). Planned as a buy, it shipped
    # them someone else's part.
    # Fitted back into THIS unit, it fills its slot as a fitted component of its own does,
    # reserved or not (_fitted_here decides it is its own; reman hunt round 3, 3 and
    # round 5, 1).
    from django.db.models import Q
    from Tracker.models import PartsStatus
    own_in_stock = (Q(component_part__reserved_for_core=core)
                    & Q(component_part__archived=False)
                    & Q(component_part__part_status=PartsStatus.IN_STOCK))
    rows = list(core.harvested_components
                .filter(is_scrapped=False, archived=False)
                .filter(Q(component_part__isnull=True) | own_in_stock)
                .select_related('component_type', 'component_part').order_by('created_at'))
    seen = {hc.pk for hc in rows}
    rows += [own for _part, own in (fitted if fitted is not None else _fitted_here(core))
             if own is not None and own.pk not in seen]
    for hc in rows:
        key = (str(hc.component_type_id), hc.position or '')
        out.setdefault(key, []).append(hc)
        loose.setdefault(str(hc.component_type_id), []).append(hc)
    return out, loose


def _scrapped_by_position(core):
    """This core's components scrapped at the bench, keyed as _harvested_by_position."""
    out, loose = {}, {}
    for hc in (core.harvested_components.filter(is_scrapped=True, archived=False)
               .select_related('component_type').order_by('created_at')):
        out.setdefault((str(hc.component_type_id), hc.position or ''), []).append(hc)
        loose.setdefault(str(hc.component_type_id), []).append(hc)
    return out, loose


def _own_for_slot(by_position, loose, ct_id, position, taken):
    """This slot's own component, the one rule the usable and the scrapped lookups read:
    the one that came out of this very position; for an unpositioned slot, any of the
    type; for a positioned one, one recorded with NO position — never another position's
    (reman hunt round 2, 12 and round 3, 9; the scrapped lookup skipped the unpositioned
    fallback, reman round 4, 7). Not one already given a slot."""
    mine = _first_untaken(by_position.get((ct_id, position or '')), taken)
    if mine is None and not position:
        mine = _first_untaken(loose.get(ct_id), taken)
    elif mine is None:
        mine = _first_untaken(by_position.get((ct_id, '')), taken)
    return mine


def _fitted_parts(core, fitted=None):
    """Parts fitted into this unit that aren't its own — recovered pool stock, purchased
    stock, another core's reserved part — by component type: each fills a slot (reman
    round 4, 2). Its own are _harvested_by_position's (_fitted_here decides which)."""
    out = {}
    for part, own in (fitted if fitted is not None else _fitted_here(core)):
        if own is None:
            out.setdefault(str(part.part_type_id), []).append(part)
    return out


def _pool_candidates(component_type, core, bom_line=None, pool_taken=()):
    """Accepted harvest from OTHER cores, admissible only if this core may pool and the
    line allows a recovered part (mes/bom.line_allows_recovery — the rule demand,
    staging and consumption read; reman round 4, 3) — and not one another slot of the
    plan read has already claimed (`pool_taken`; round 4, 1).

    Deliberately excludes anything reserved to a different core — `reserved_for_core`
    is the existing rule and this is a read of it, not a second copy.
    """
    from Tracker.services.mes.bom import line_allows_recovery, usable_stock_parts

    if not core.allows_pooled_harvest:
        return []
    if bom_line is not None and not line_allows_recovery(bom_line):
        return []
    # Through the shared base, which also requires IN_STOCK. This used to filter on
    # reserved and archived only, so a recovered part already installed in another
    # unit could still be offered as a candidate.
    qs = (
        usable_stock_parts(component_type.id, tenant=core.tenant, for_reman=True)
        .exclude(harvested_from__isnull=True)
        .exclude(id__in=[pk for pk in pool_taken])
        .select_related('harvested_from')
        .order_by('created_at', 'pk')[:5]   # oldest stock first, ties fixed (12/17)
    )
    return [
        Candidate(
            kind='HARVESTED_POOL', id=str(p.id), label=p.ERP_id,
            grade=getattr(p.harvested_from, 'condition_grade', None),
            detail='recovered stock',
        )
        for p in qs
    ]


def _purchased_candidates(component_type):
    """Stock lots of this component type — new or used-purchased alike.

    `MaterialLot` holds purchased PART TYPES as well as raw material, which is what
    makes a component bought from a core specialist an ordinary BUY line. Note it
    carries no condition grade, so a used-purchased lot cannot be ranked against
    graded harvest (see the design's open question 7).
    """
    from Tracker.models import MaterialLot

    # The lot rules in one home (reman round 5, 5): on hand and not shelf-life expired
    # (usable), and ours (our_stock) — a hand filter offered expired and customers' lots.
    qs = (MaterialLot.objects.usable().our_stock()  # tenant-safe: .objects auto-scopes to the request tenant
          .filter(material_type=component_type, quantity_remaining__gt=0, archived=False)
          .select_related('supplier')[:5])
    return [
        Candidate(
            kind='PURCHASED', id=str(lot.id), label=lot.lot_number, grade=None,
            detail=f"{lot.quantity_remaining} on hand"
                   + (f" — {lot.supplier.name}" if lot.supplier_id else ''),
        )
        for lot in qs
    ]


# How `findings.apply_finding` records a finding in the notes:
#   "<label> (<who, when>): grade B → SCRAP. <what the bench found>"
_APPLIED_FINDING = re.compile(r"\(.*?\): grade \S+ → \S+\.\s*(?P<text>.+)$")


def _bench_note(component) -> str:
    """What the bench found: the latest applied finding's text, without its stamp — the
    notes also keep the teardown remark and every earlier finding. Falls back to the
    notes as written when no finding was applied."""
    notes = (getattr(component, 'condition_notes', '') or '').strip()
    for line in reversed(notes.splitlines()):
        m = _APPLIED_FINDING.search(line.strip())
        if m:
            return m.group('text').strip()
    return notes


def _with_note(finding: str, component) -> str:
    """A slot's finding, with what the bench found about the component if anything."""
    note = _bench_note(component)
    return f"{finding} — {note}" if note else finding


def _own_candidate(component) -> 'Candidate':
    """This unit's own component as a candidate: the component itself, or — accepted to
    stock and reserved to this unit — the part it became, fitted through the part path
    (its reservation admits it to this core only: reservation.assert_core_allowed)."""
    if component.component_part_id:
        part = component.component_part
        return Candidate(kind='RESERVED_THIS_CORE', id=str(part.id), label=part.ERP_id,
                         grade=component.condition_grade,
                         detail='from this unit (in stock, reserved)')
    return Candidate(kind='HARVESTED_THIS_CORE', id=str(component.id),
                     label=component.original_part_number or str(component),
                     grade=component.condition_grade, detail='from this unit')


def _first_untaken(components, taken):
    return next((c for c in components or [] if c.id not in taken), None)


def _resolve_slot(core, component_type, position, bom_line, own, loose, warnings,
                  torn_down=True, taken=None, scrapped=None, fitted=None, pool_taken=None):
    """Propose a resolution for one slot, and say why.

    The reason is not decoration: a planner confirming "grade B, original, within
    spec" is doing something different from one confirming a blank default, and the
    over-and-above quote has to show a customer WHY a line costs money.

    `taken`: the components already given a slot in this plan. Each fills at most one
    — every unpositioned slot of a quantity-N line read the same first component, so
    one recovered nozzle "filled" four slots and three missing ones went unbought
    (reman hunt 2026-12-09, R1).

    Pool parts are ASSIGNED the same way (reman round 4, 1): `pool_taken` is every pool
    part a slot of the plan read has claimed — across cores when the caller reads
    several (demand) — and a slot with none left unclaimed resolves REPLACE_BUY. A part
    already fitted into this unit fills a slot (`fitted`; round 4, 2).
    """
    taken = taken if taken is not None else set()
    pool_taken = pool_taken if pool_taken is not None else set()
    ct_id = str(component_type.id)

    # This slot's own component (_own_for_slot: its position, else none recorded).
    mine = _own_for_slot(own, loose, ct_id, position, taken)
    if mine is not None:
        taken.add(mine.id)

    candidates = []
    if mine is not None:
        candidates.append(_own_candidate(mine))
    candidates += _pool_candidates(component_type, core, bom_line, pool_taken)
    candidates += _purchased_candidates(component_type)

    # A line that takes no recovered part buys new every time, whatever the old part's
    # grade — its own included (mes/bom.line_allows_recovery; reman round 6, 8).
    from Tracker.services.mes.bom import line_allows_recovery
    if mine is not None and bom_line is not None and not line_allows_recovery(bom_line):
        return Slot(
            position=position, component_type_id=ct_id,
            component_type_name=component_type.name,
            bom_line_id=str(bom_line.id),
            finding=_with_note(f"Grade {mine.condition_grade}, from this unit", mine),
            resolution=REPLACE_BUY,
            reason='this line takes a new part every time',
            candidates=candidates,
        )

    if mine is not None and mine.condition_grade in SERVICEABLE_GRADES:
        return Slot(
            position=position, component_type_id=ct_id,
            component_type_name=component_type.name,
            bom_line_id=str(bom_line.id) if bom_line else None,
            finding=_with_note(f"Grade {mine.condition_grade}, from this unit", mine),
            resolution=REUSE,
            reason='serviceable as found',
            candidates=candidates,
        )

    if mine is not None and mine.condition_grade in RECONDITIONABLE_GRADES:
        return Slot(
            position=position, component_type_id=ct_id,
            component_type_name=component_type.name,
            bom_line_id=str(bom_line.id) if bom_line else None,
            finding=_with_note(f"Grade {mine.condition_grade}, from this unit", mine),
            resolution=RECONDITION,
            reason='below serviceable grade — work needed before it goes back',
            candidates=candidates,
        )

    lost = None
    if mine is None and torn_down:
        # Recovered but scrapped at the bench: what the customer is deciding on is that
        # finding ("hairline crack at the needle guide"), not "not recovered".
        # One finding per scrapped component, as for the usable ones (R1), and found by
        # the same rule (_own_for_slot).
        if scrapped is None:
            scrapped = _scrapped_by_position(core)
        lost = _own_for_slot(scrapped[0], scrapped[1], ct_id, position, taken)
        if lost is not None:
            taken.add(lost.id)
    if mine is not None:
        finding = _with_note(f"Grade {mine.condition_grade}", mine)
    elif lost is not None:
        finding = _with_note("scrapped at the bench", lost)
    elif torn_down:
        finding = 'not recovered from this unit'
    else:
        # Before teardown NOTHING has been recovered, so "not recovered" would read as
        # a missing part rather than an unopened unit. The distinction matters: one is
        # a shortage, the other is an estimate.
        finding = 'not torn down yet'
    # Already fitted into this unit — a pool part, a purchased stock part: it fills the
    # slot, whatever it is (round 4, 2). The slot keeps a replacement's resolution (the
    # repair it raised stands); demand counts nothing for it.
    fit = _first_untaken((fitted or {}).get(ct_id), taken)
    if fit is not None:
        taken.add(fit.id)
        from Tracker.models import HarvestedComponent
        recovered = HarvestedComponent.objects.filter(component_part=fit).exists()  # tenant-safe: keyed to an in-tenant part
        return Slot(
            position=position, component_type_id=ct_id,
            component_type_name=component_type.name,
            bom_line_id=str(bom_line.id) if bom_line else None,
            finding=finding, resolution=REPLACE_POOL if recovered else REPLACE_BUY,
            reason=f"{fit.ERP_id} fitted", candidates=candidates, filled_by=fit.ERP_id,
        )
    pool = [c for c in candidates if c.kind == 'HARVESTED_POOL']
    if pool:
        # Assigned, not netted: this slot claims one; the next slot sees the rest.
        pool_taken.add(pool[0].id)
        return Slot(
            position=position, component_type_id=ct_id,
            component_type_name=component_type.name,
            bom_line_id=str(bom_line.id) if bom_line else None,
            finding=finding, resolution=REPLACE_POOL,
            reason=f"recovered stock: {pool[0].label}",
            candidates=candidates, claimed=pool[0].id,
        )

    if not core.allows_pooled_harvest and mine is None:
        warnings.append(
            f"{component_type.name} at {position or 'unpositioned'}: this unit goes back "
            "to its customer, so recovered stock from other cores is not offered."
        )
    return Slot(
        position=position, component_type_id=ct_id,
        component_type_name=component_type.name,
        bom_line_id=str(bom_line.id) if bom_line else None,
        finding=finding, resolution=REPLACE_BUY,
        # Before teardown this is a worst-case estimate, not a shortage — saying
        # "nothing serviceable available" of an unopened unit would read as a finding.
        reason=('teardown may yet recover this — costed as a purchase'
                if not torn_down else 'nothing serviceable available'),
        candidates=candidates,
    )


def override_refusal(core, bom_line, resolution) -> str | None:
    """Why a planner can't set this slot to `resolution`, or None. Recovered stock stays
    closed where it is closed to the plan (user ruling 2026-12-15; reman round 6, 5): on
    a customer's own unit, and on a line that takes no recovered part
    (mes/bom.line_allows_recovery)."""
    if resolution != REPLACE_POOL:
        return None
    from Tracker.services.mes.bom import line_allows_recovery
    if core is not None and not core.allows_pooled_harvest:
        return (f"{core.core_number} goes back to its customer and is rebuilt with its own "
                "parts; recovered stock from other units isn't offered.")
    if bom_line is not None and not line_allows_recovery(bom_line):
        return "This line takes a new part every time; recovered stock isn't offered."
    return None


def _overrides_by_slot(core) -> dict:
    """The planner's overrides, keyed by (bom_line, position, slot) — one slot each."""
    from Tracker.models import RebuildSlotOverride
    return {
        (str(o.bom_line_id), o.position or '', o.slot): o
        for o in RebuildSlotOverride.objects.filter(  # tenant-safe: .objects auto-scopes to the request tenant
            core=core, archived=False)
    }


def _apply_overrides(core, slots, slot_lines):
    """Replace proposed resolutions with the planner's, where one was recorded.

    Keyed on (bom_line, position, slot) — what identifies one slot — so an override
    survives re-running the proposal, which is the whole point: the plan is recomputed
    on every request and a decision must not be. Unpositioned slots of one line each
    have their own number: keyed on (line, blank), one override rewrote all N (R4).
    """
    overrides = _overrides_by_slot(core)
    if not overrides:
        return slots

    out = []
    for slot, line in zip(slots, slot_lines):
        o = overrides.get((str(line.id), slot.position or '', slot.slot))
        if o is None:
            out.append(slot)
            continue
        out.append(replace(
            slot,
            resolution=o.resolution,
            reason=o.reason,
            is_overridden=True,
            proposed_resolution=slot.resolution,
            override_id=str(o.id),
        ))
    return out


def _repair_step_ids(core) -> set:
    """Ids of the Repair nodes on this unit's process (steps carrying a repair code)."""
    from Tracker.models import ProcessStep

    part = getattr(core, 'part', None)
    process = part.work_order.process if part is not None and part.work_order_id else None
    if process is None:
        return set()
    return {str(sid) for sid in ProcessStep.objects.filter(  # tenant-safe: scoped by the process FK
        process=process, step__repair_code__isnull=False).values_list('step_id', flat=True)}


def resolve_rebuild_plan(core, *, pool_taken=None) -> RebuildPlan:
    """Propose what goes back into `core`, slot by slot. Writes nothing.

    The kit is the released assembly BOM filtered to this unit's route: a line
    consumed on the main line is always in it, and a line consumed at a Repair node
    drops only when that repair isn't expected (`_repair_step_ids` against the
    scope's expected repairs) — reported as a warning, not dropped silently.

    `pool_taken`: the recovered pool parts slots have already claimed, shared by a
    caller reading several cores at once (demand) so one part fills one slot across
    all of them (reman round 4, 1). Updated in place.
    """
    from Tracker.services.mes.bom_explosion import _released_bom

    warnings = []
    bom = _released_bom(core.core_type)
    if bom is None:
        return RebuildPlan(
            core_id=str(core.id), core_number=core.core_number,
            fulfilment_mode=core.fulfilment_mode, bom_revision=None,
            entry_scope=None, slots=[], expected_repairs=[],
            warnings=[
                f"No released assembly BOM for {core.core_type.name}. A rebuild kit "
                "cannot be proposed until one is released."
            ],
        )

    fitted_here = _fitted_here(core)   # one lookup; own vs not decided once (round 5, 1)
    own, loose = _harvested_by_position(core, fitted_here)
    scrapped = _scrapped_by_position(core)
    fitted = _fitted_parts(core, fitted_here)
    pool_taken = pool_taken if pool_taken is not None else set()
    used_positions = {}
    overrides = _overrides_by_slot(core)
    # Opened: disassembled, or anywhere past it. This read `== 'DISASSEMBLED'`, so a
    # unit already IN_REBUILD was told "has not finished teardown … every slot reads
    # as a purchase" on the very page its rebuild is run from.
    from Tracker.models.core_stage_meaning import UNOPENED
    torn_down = core.status not in UNOPENED
    if not torn_down:
        warnings.append(
            "This core has not finished teardown, so nothing has been recovered from it "
            "yet and every slot reads as a purchase. Useful as a worst-case estimate of "
            "what a rebuild would cost — not as a kit."
        )
    slots = []
    slot_lines = []   # parallel to `slots`: the BOM line each slot came from
    taken = set()     # components given a slot: each fills one (R1)
    # `.objects` scopes by tenant but does NOT exclude soft-deleted rows, so every
    # query in this module says `archived=False` explicitly.
    lines = (bom.lines.filter(archived=False)
             .select_related('component_type').order_by('line_number'))
    for line in lines:
        if line.component_type_id is None:
            continue  # a raw-material line has no instance identity to assign
        qty = int(line.quantity or 1)
        positions = _positions_for(core.core_type, line.component_type, qty, bom_line=line,
                                   used=used_positions)
        unpositioned = 0
        for i in range(qty):
            slot = _resolve_slot(
                core, line.component_type, positions[i], line, own, loose, warnings,
                torn_down=torn_down, taken=taken, scrapped=scrapped, fitted=fitted,
                pool_taken=pool_taken,
            )
            if not positions[i]:
                unpositioned += 1
                slot = replace(slot, slot=unpositioned)
            # Overridden away from the pool: its claim goes back before the next slot (or
            # the next core read in demand) resolves (reman round 5, 2). Overridden onto
            # it: it claims a part the same way a proposed one does (round 6, 5).
            o = overrides.get((str(line.id), slot.position or '', slot.slot))
            if o is not None and o.resolution != REPLACE_POOL and slot.claimed:
                pool_taken.discard(slot.claimed)
            elif (o is not None and o.resolution == REPLACE_POOL and not slot.claimed
                  and not slot.filled_by):
                free = _pool_candidates(line.component_type, core, line, pool_taken)
                if free:
                    pool_taken.add(free[0].id)
                    slot = replace(slot, claimed=free[0].id)
                else:
                    warnings.append(
                        f"{line.component_type.name} at {slot.position or 'unpositioned'}: "
                        "planned from recovered stock, but none is free yet — it waits on "
                        "a part being recovered.")
            slots.append(slot)
            slot_lines.append(line)

    # Overrides land BEFORE scope is derived. A planner who changes a slot from
    # replace-to-recondition is changing what work the unit needs, so scope has to be
    # computed from the decided resolutions rather than the proposed ones.
    slots = _apply_overrides(core, slots, slot_lines)

    # Scope is derived FROM the resolved slots, not beside them: a repair code is
    # raised by a slot resolution, so resolving the two separately is how they drift.
    from Tracker.services.reman.scope import resolve_scope

    scope = resolve_scope(core, slots)
    warnings.extend(scope.warnings)

    # Drop slots the unit won't reach. Every op on the main line runs, so a line
    # consumed there is always in the kit; a line consumed at a Repair node is in it
    # only when that repair is expected — its code raised (repair_routing). A line with
    # no consuming step can't be placed, so it stays.
    raising_slots = list(slots)
    # Repair nodes this unit isn't expected to reach: what they consume isn't in the kit,
    # nor demand (the one set demand reads too; reman round 6, 7).
    unexpected = _repair_step_ids(core) - set(scope.step_ids)
    in_kit, dropped = [], 0
    for slot, line in zip(slots, slot_lines):
        step_id = str(line.consumed_at_step_id) if line.consumed_at_step_id else None
        if step_id is None or step_id not in unexpected:
            in_kit.append(slot)
        else:
            dropped += 1
            # Out of the kit: its pool claim goes back for the next slot or core (6).
            if slot.claimed:
                pool_taken.discard(slot.claimed)
    slots = in_kit
    if dropped:
        warnings.append(
            f"{dropped} BOM line(s) are consumed at repairs this unit isn't expected to "
            "need and are not in the kit."
        )

    return RebuildPlan(
        core_id=str(core.id), core_number=core.core_number,
        fulfilment_mode=core.fulfilment_mode,
        bom_revision=bom.revision, entry_scope=scope.entry_scope,
        slots=slots, expected_repairs=scope.expected_repairs, warnings=warnings,
        raising_slots=raising_slots, unexpected_repair_steps=sorted(unexpected),
    )
