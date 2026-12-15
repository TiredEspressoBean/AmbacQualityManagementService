"""Cycle counting — a little at a time, all year, instead of one big stocktake.

A count's scope is one LOCATION (everything kept there) or one ITEM — a material or a
part type, wherever it's kept (user decision 2026-11-04). Scheduling is by item, the
walk by location (services/mes/count_cadence).

1. **Start**: UQMES snapshots what it expects — each lot and what's left of it, each
   serialised unit, and where each is kept.
2. **Count**: the counter enters what's there (a quantity per lot, present or not per
   unit) and scans anything found that isn't on the list — at this location, or, in an
   item count, at the location they name. A *blind* count hides the expected
   quantities while counting, so the counter counts rather than confirms.
3. **Submit**: the differences are worked out — short, over, missing, found.
4. **Apply** (a lead, `apply_cyclecount`): each difference gets a reason code (why the
   record was off); lines outside their class's tolerance also need a note. UQMES's own
   records are corrected — each lot's quantity moved by the difference counted (a
   recorded adjustment), and anything found moved to where it was found (a recorded
   move). A unit that wasn't found is reported, never changed: where it went is a
   question for a person, so it waits on the *missing units* list until it turns up or
   someone says what became of it.
5. **Key into Glovia**: Glovia is the stock register, bridged by hand. An applied
   count's differences wait on the *to key* list (one export across counts) until a
   person marks them keyed.
"""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

# Why the record was off — the lead picks one per difference when applying, so accuracy
# can be read by cause, not just by how often.
REASONS = [
    ("NOT_BOOKED", "Used or moved without being booked"),
    ("SCRAPPED", "Damaged or scrapped, not booked"),
    ("MISPLACED", "Kept in the wrong place"),
    ("RECEIVED_WRONG", "Received wrong"),
    ("COUNT_ERROR", "An earlier count was wrong"),
    ("UNKNOWN", "Not known"),
]
REASON_CODES = {c for c, _ in REASONS}
# Units that have left for good aren't stock to count — or to chase.
GONE = ("SCRAPPED", "CANCELLED", "SHIPPED", "DISMANTLED", "RMA_CLOSED", "INSTALLED")
# Stock a count can adjust: accepted and partly drawn lots. A rejected, held or still-in-
# receiving lot at the location can't be adjusted (adjust_quantity refuses it), and one
# such line failed the whole apply (supply round 1, S3); its quantity is settled by its
# disposition or its inspection, not a count. The on-hand set (MaterialLot.on_hand).
from Tracker.models.mes_standard import LOT_ON_HAND_STATUSES as COUNTABLE_LOT_STATUSES  # noqa: E402


def _num(v):
    return None if v is None or v == "" else float(Decimal(str(v)))


def _who(user):
    return user if getattr(user, "is_authenticated", False) else None


def _lot_line(lot, *, found=False):
    loc = lot.location
    return {"kind": "LOT", "id": str(lot.id), "label": lot.lot_number, "item": lot.item_name or "",
            "unit": lot.unit_of_measure, "expected": 0 if found else float(lot.quantity_remaining),
            "counted": None, "found_here": found,
            "system_location": loc.name if loc else (lot.storage_location or ""),
            "location_id": str(loc.id) if loc else None, "found_at": None, "note": ""}


def _part_line(part, *, found=False):
    loc = part.location
    return {"kind": "PART", "id": str(part.id), "label": part.ERP_id,
            "item": part.part_type.name if part.part_type_id else "", "unit": "EA",
            "expected": 0 if found else 1, "counted": None, "found_here": found,
            "system_location": loc.name if loc else (part.storage_location or ""),
            "location_id": str(loc.id) if loc else None, "found_at": None, "note": ""}


def start_count(tenant, user, *, location=None, material=None, part_type=None, blind=False):
    """Start a count of a location (a name or id), or of a material or part type (an id)
    wherever it's kept. One open count per scope."""
    from Tracker.models import CycleCount, Material, MaterialLot, Parts, PartTypes
    from Tracker.services.mes.locations import resolve_location

    if sum(x is not None and x != "" for x in (location, material, part_type)) != 1:
        raise ValueError("Count one location, or one material or part type.")
    started_by = _who(user)
    if location:
        # One location exactly, not the ones inside it: a bin is counted as a bin, so what's
        # found here can be moved here without flattening the rack's bins into the rack.
        loc = resolve_location(tenant, location)
        if CycleCount.objects.filter(tenant=tenant, location=loc, status="OPEN").exists():  # tenant-safe: explicit tenant filter
            raise ValueError(f"{loc.name} already has a count open — finish or submit it first.")
        lots = (MaterialLot.objects.filter(tenant=tenant, archived=False, location=loc,  # tenant-safe: explicit tenant filter
                                           quantity_remaining__gt=0).on_hand()
                .select_related("location").order_by("lot_number"))
        parts = (Parts.objects.filter(tenant=tenant, archived=False, location=loc)  # tenant-safe: explicit tenant filter
                 .exclude(part_status__in=GONE).select_related("part_type", "location").order_by("ERP_id"))
        scope = {"location": loc}
    elif material:
        mat = Material.objects.filter(tenant=tenant, pk=material).first()  # tenant-safe: explicit tenant filter
        if mat is None:
            raise ValueError("That material wasn't found.")
        if CycleCount.objects.filter(tenant=tenant, material=mat, status="OPEN").exists():  # tenant-safe: explicit tenant filter
            raise ValueError(f"{mat.name} already has a count open — finish or submit it first.")
        lots = (MaterialLot.objects.filter(tenant=tenant, archived=False, material=mat,  # tenant-safe: explicit tenant filter
                                           quantity_remaining__gt=0, location__isnull=False).on_hand()
                .select_related("location").order_by("location__name", "lot_number"))
        parts = Parts.objects.none()
        scope = {"material": mat}
    else:
        pt = PartTypes.objects.filter(tenant=tenant, pk=part_type).first()  # tenant-safe: explicit tenant filter
        if pt is None:
            raise ValueError("That part type wasn't found.")
        if CycleCount.objects.filter(tenant=tenant, part_type=pt, status="OPEN").exists():  # tenant-safe: explicit tenant filter
            raise ValueError(f"{pt.name} already has a count open — finish or submit it first.")
        # Stock in a location: units on the floor in a work cell aren't stock to count.
        lots = (MaterialLot.objects.filter(tenant=tenant, archived=False, material_type=pt,  # tenant-safe: explicit tenant filter
                                           quantity_remaining__gt=0, location__isnull=False).on_hand()
                .select_related("location").order_by("location__name", "lot_number"))
        parts = (Parts.objects.filter(tenant=tenant, archived=False, part_type=pt, location__isnull=False)  # tenant-safe: explicit tenant filter
                 .exclude(part_status__in=GONE).select_related("part_type", "location")
                 .order_by("location__name", "ERP_id"))
        scope = {"part_type": pt}
    lines = [_lot_line(l) for l in lots] + [_part_line(p) for p in parts]
    return CycleCount.objects.create(tenant=tenant, blind=blind, lines=lines, started_by=started_by,
                                     **scope)


# --- one reading per counted line (inventory hunt 2026-12-08, rule 1) ------------------
#
# A count compares what the counter saw with what the system held AT THE MOMENT THEY
# COUNTED — not at the start. Each counted line keeps that reading (`at_count`: how
# much, where, in what status). The difference is counted − reading, and applying moves
# what's left now by it; so a draw before the counter got there isn't taken off twice
# (D), and a lot recorded in the bin after the start isn't "found" (O). A line whose lot
# or unit has moved, or left countable stock, since it was counted is left alone and
# flagged (moved_since / status_changed): not applied, not scored, no reason asked (G, I).
# So is one another count has corrected since it was counted (recounted; round 3).

def _reading(obj, kind) -> dict:
    """What the system holds for a lot or unit right now."""
    if kind == "LOT":
        qty, status = float(obj.quantity_remaining), obj.status
    else:
        qty, status = 1.0, obj.part_status
    return {"qty": qty, "location_id": str(obj.location_id) if obj.location_id else None,
            "status": status, "at": timezone.now().isoformat()}


def _place(line):
    """Where the line was counted: where it was found; for a listed line in an item
    count, where the system had it when it was counted (`counted_where`); else where it
    was listed."""
    return line.get("found_at") or line.get("counted_where") or line.get("location_id")


def _at_count(line) -> dict:
    """The line's reading when counted. A line counted before readings were kept reads
    as it was judged then: listed at the snapshot, found from what it held at the scan
    (`qty` None when not even that was kept — applied as an absolute count)."""
    if line.get("at_count"):
        return line["at_count"]
    if line.get("found_here"):
        return {"qty": line.get("system_at_scan"), "location_id": line.get("location_id"),
                "status": None}
    return {"qty": float(line.get("expected") or 0), "location_id": line.get("location_id"),
            "status": None}


def _difference(line):
    """(kind, reading, counted − reading) for a counted line, or None when it matched.

    Recorded where it was counted: SHORT / OVER / MISSING against the reading. Recorded
    elsewhere: FOUND_HERE if something was counted (moved here, its quantity corrected),
    and nothing if not — it wasn't here, and the record said so."""
    if line.get("counted") is None:
        return None
    # In Decimal: float subtraction gave "−3.200000000000001" on the sheet keyed into
    # Glovia, and on the screen (reports hunt 2b, B6). Returned as the floats those
    # exact numbers are.
    from decimal import Decimal
    counted_d = Decimal(str(line["counted"]))
    r = _at_count(line)
    qty_d = Decimal(str(r.get("qty") or 0))
    counted, qty, diff = float(counted_d), float(qty_d), float(counted_d - qty_d)
    if r.get("location_id") != _place(line):
        return ("FOUND_HERE", qty, diff) if counted_d > 0 else None
    if counted_d == qty_d:
        return None
    if counted_d == 0:
        return "MISSING", qty, -qty
    return ("SHORT" if counted_d < qty_d else "OVER"), qty, diff


def _judged(line, cls, policy):
    """judge() against the reading: found elsewhere is a miss, not here and not found a
    hit, and otherwise the class's tolerance on the difference from the reading."""
    from Tracker.services.mes.count_cadence import judge
    r = _at_count(line)
    here = r.get("location_id") == _place(line)
    return judge({**line, "expected": float(r.get("qty") or 0) if here else 0.0,
                  "found_here": not here}, cls, policy)


def _left_alone(line, now, recounted=frozenset()) -> tuple[bool, bool, bool]:
    """(moved since counted, status changed since counted, corrected by another count
    since counted) — read from the line once applied; before, from the lot or unit as it
    is now (`now`: {(kind, id): (location, status)}) and the other counts applied since
    (`recounted`: {(kind, id)}, `_recounted`)."""
    if not now or any(k in line for k in ("moved_since", "status_changed", "recounted")):
        return (bool(line.get("moved_since")), bool(line.get("status_changed")),
                bool(line.get("recounted")))
    key = (line.get("kind"), str(line.get("id")))
    current = now.get(key)
    if current is None:
        return False, False, False
    location, status = current
    moved = location != _at_count(line).get("location_id")
    from Tracker.services.mes.locations import UNMOVABLE_PART_STATUSES
    gone = (status not in COUNTABLE_LOT_STATUSES if line.get("kind") == "LOT"
            else status in GONE or status in UNMOVABLE_PART_STATUSES)
    return moved, gone, key in recounted


def _counted_at(line, count):
    at = (line.get("at_count") or {}).get("at")
    return parse_datetime(at) if at else count.created_at


def _recounted(count) -> set:
    """{(kind, id)} of this count's lines that ANOTHER count has corrected since they were
    counted: applied after this line's reading, with a difference it applied (not one it
    left alone). Overlapping counts are allowed — a location walked while its item is
    counted, or a second count of a scope started before the first was applied — but
    each applying counted − its own reading corrected the same shortfall twice: 10 → 7
    → 4 (round 3; user ruling: the later one leaves the line alone, like a move). Read
    from the counts' own applied lines, so nothing new is stored."""
    from Tracker.models import CycleCount
    readings = {(l.get("kind"), str(l.get("id"))): _counted_at(l, count)
                for l in count.lines if l.get("counted") is not None}
    if not readings:
        return set()
    out = set()
    for other in (CycleCount.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=count.tenant, status="APPLIED", applied_at__gt=min(readings.values()))
            .exclude(pk=count.pk).only("id", "lines", "applied_at")):
        for l in other.lines or []:
            key = (l.get("kind"), str(l.get("id")))
            if (key in readings and other.applied_at > readings[key]
                    and _difference(l) is not None
                    and not any(l.get(k) for k in ("moved_since", "status_changed", "recounted"))):
                out.add(key)
    return out


def _now(count) -> dict:
    """{(kind, id): (location id, status)} for every counted lot and unit, as they are."""
    from Tracker.models import MaterialLot, Parts
    ids = {"LOT": [], "PART": []}
    for line in count.lines:
        if line.get("counted") is not None and line.get("kind") in ids:
            ids[line["kind"]].append(line["id"])
    now = {}
    for i, loc, status in MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=count.tenant, pk__in=ids["LOT"]).values_list("id", "location_id", "status"):
        now[("LOT", str(i))] = (str(loc) if loc else None, status)
    for i, loc, status in Parts.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=count.tenant, pk__in=ids["PART"]).values_list("id", "location_id", "part_status"):
        now[("PART", str(i))] = (str(loc) if loc else None, status)
    return now


def _location(tenant, location_id):
    from Tracker.models import StorageLocation
    return StorageLocation.objects.filter(tenant=tenant, pk=location_id).first()  # tenant-safe: explicit tenant filter


def _belongs(count, obj, kind) -> bool:
    """Is a found lot or unit the counted item (an item count only takes its own)?"""
    if count.location_id:
        return True
    if kind == "LOT":
        return (obj.material_id == count.material_id if count.material_id
                else obj.material_type_id == count.part_type_id)
    return bool(count.part_type_id) and obj.part_type_id == count.part_type_id


def record_count(count, entries: list[dict]):
    """Merge what was counted. Each entry is ``{kind, id, counted, note, found_at}``; an
    entry for a lot or unit not on the list is something found — at this location, or,
    in an item count, at `found_at` (a location name or id), which is then required."""
    from Tracker.models import MaterialLot, Parts
    from Tracker.services.mes.locations import move_refusal, resolve_location
    if count.status != "OPEN":
        raise ValueError(f"{count.count_number} is {count.get_status_display().lower()} — it can't be changed.")
    lines = list(count.lines)
    index = {(l["kind"], l["id"]): l for l in lines}
    # Every lot and unit named, as it is now: a found one becomes a line, and each one
    # counted keeps this as its reading.
    named = {"LOT": [str(e["id"]) for e in entries if e["kind"] == "LOT"],
             "PART": [str(e["id"]) for e in entries if e["kind"] != "LOT"]}
    objs = {("LOT", str(o.id)): o for o in MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=count.tenant, pk__in=named["LOT"]).select_related("location")}
    objs.update({("PART", str(o.id)): o for o in Parts.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=count.tenant, pk__in=named["PART"]).select_related("part_type", "location")})
    for e in entries:
        key = (e["kind"], str(e["id"]))
        line = index.get(key)
        obj = objs.get(key)
        if line is None:
            if e["kind"] == "LOT":
                if obj is None:
                    raise ValueError("A lot in this count wasn't found.")
                # Only stock a count can adjust — the snapshot's rule. A rejected, held or
                # used-up lot found here failed the apply and blocked the whole count
                # (inventory hunt 2026-12-08 #9, the found-lot path of S3).
                if obj.status not in COUNTABLE_LOT_STATUSES:
                    raise ValueError(
                        f"Lot {obj.lot_number} is {obj.get_status_display().lower()} — a count "
                        "can't take it; its quantity is settled by its inspection or disposition. "
                        "Note where it was found instead.")
                line = _lot_line(obj, found=True)
            else:
                if obj is None:
                    raise ValueError("A unit in this count wasn't found.")
                # One that has left for good isn't stock to find (the snapshot leaves it
                # out too); whether it can be moved here is checked with the count below.
                if obj.part_status in GONE:
                    raise ValueError(
                        f"{obj.ERP_id} is {obj.get_part_status_display().lower()} — a count "
                        "can't take it. Note where it was found instead.")
                line = _part_line(obj, found=True)
            if not _belongs(count, obj, e["kind"]):
                raise ValueError(f"{line['label']} isn't {count.scope_name} — count it in its own count.")
            if count.location_id:
                line["found_at"] = str(count.location_id)
            else:
                where = e.get("found_at")
                if not where:
                    raise ValueError(f"{line['label']}: say where it was found.")
                line["found_at"] = str(resolve_location(count.tenant, where).id)
            lines.append(line)
            index[key] = line
        if "counted" in e:
            counted = _num(e["counted"])
            if counted is not None and counted < 0:
                raise ValueError(f"{line['label']}: a count can't be negative.")
            # Counted now: first counted, or its count changed (or came back after being
            # cleared). The page resends every line on each save, scan and submit; a line
            # resent unchanged keeps what it was counted against. Re-reading on every
            # resend took a draw or a move since counting as part of the reading, so the
            # draw stayed on the record and the move was undone (batch 10 regression,
            # round 3).
            fresh = (counted is not None and obj is not None
                     and (counted != line.get("counted") or not line.get("at_count")))
            # An item count's listed line is entered on its row wherever the counter found
            # it — the page asks no location for it. Counted where the system has it now:
            # read as counted at the snapshot's place, a lot moved since was "found" there
            # and moved back by apply (round 3). A location count's lines are counted at
            # its location.
            if fresh and not count.location_id and not line.get("found_here"):
                line["counted_where"] = str(obj.location_id) if obj.location_id else None
            # Counted where the system doesn't have it: applying will move it here, so it
            # is taken only if that move could be made — the move's own check (a held-only
            # cage, a unit at a vendor), refused now with the message apply would give,
            # rather than failing the whole count when applied (round 2, 2026-12-08).
            if fresh and counted:
                place = _place(line)
                if place and str(obj.location_id or "") != place:
                    refusal = move_refusal(_location(count.tenant, place),
                                           **({"lot": obj} if line["kind"] == "LOT" else {"part": obj}))
                    if refusal:
                        raise ValueError(refusal)
            # What the system held as it was counted — the figure it's compared with.
            if counted is None or obj is None:
                line.pop("at_count", None)
            elif fresh:
                line["at_count"] = _reading(obj, line["kind"])
            line["counted"] = counted
        if "note" in e:
            line["note"] = (e["note"] or "").strip()
    count.lines = lines
    count.save(update_fields=["lines", "updated_at"])
    return count


def submit_count(count, user):
    """Close counting. A line nobody counted stays uncounted: it is left out of the
    differences and never applied, so a skipped shelf isn't written off as missing (user
    decision 2026-10-26). A counter who finds a spot empty enters 0."""
    if count.status != "OPEN":
        raise ValueError(f"{count.count_number} is already {count.get_status_display().lower()}.")
    count.status = "SUBMITTED"
    count.submitted_by = _who(user)
    count.submitted_at = timezone.now()
    count.save(update_fields=["status", "submitted_by", "submitted_at", "updated_at"])
    return count


def not_counted(count) -> int:
    """Lines left blank — expected here, but nobody said whether they are."""
    return sum(1 for line in count.lines if line.get("counted") is None)


def send_back(count, user, reason: str):
    """A lead sends a submitted count back for a recount, before it's applied (user
    decision 2026-10-26, Corrections #29). It reopens with what was entered, for the
    counter to correct; the reason is kept on the count's record. An applied count is
    final."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import CycleCount, RecordEdit
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why it's going back for a recount.")
    if count.status != "SUBMITTED":
        raise ValueError(f"{count.count_number} is {count.get_status_display().lower()} — only a "
                         f"submitted count, not yet applied, can go back for a recount.")
    with transaction.atomic():
        RecordEdit.objects.create(
            tenant=count.tenant, content_type=ContentType.objects.get_for_model(CycleCount),
            object_id=count.id, field_name="status", old_value="SUBMITTED", new_value="OPEN",
            reason=reason, edited_by=user)
        count.status = "OPEN"
        count.submitted_by = None
        count.submitted_at = None
        count.save(update_fields=["status", "submitted_by", "submitted_at", "updated_at"])
    return count


def variances(count) -> list[dict]:
    """Every line that doesn't match, with what kind of difference it is — and, by its
    item's ABC class, whether that's still within tolerance (services/mes/count_cadence)."""
    from Tracker.services.mes.count_cadence import count_policy, line_classes
    policy = count_policy(count.tenant)
    classes = line_classes(count.tenant, count.lines)
    # Each lot and unit as it is now — to tell which have moved or left stock since
    # they were counted. An applied count reads its flags from the lines instead.
    now = _now(count) if count.status != "APPLIED" else {}
    recounted = _recounted(count) if now else set()
    out = []
    for line in count.lines:
        d = _difference(line)
        if d is None:
            continue
        kind, reading, difference = d
        moved, status_changed, by_another = _left_alone(line, now, recounted)
        alone = moved or status_changed or by_another
        if "within_tolerance" in line:  # applied: as judged then
            cls, within, tol = line["abc_class"], line["within_tolerance"], line.get("tolerance", 0.0)
        elif alone:  # not judged: the count says nothing about it now
            cls, within, tol = line.get("abc_class") or "C", True, 0.0
        else:
            cls = classes.get((line.get("kind"), str(line.get("id"))), "C")
            within, tol = _judged(line, cls, policy)
        out.append({**line, "expected": reading, "difference": difference, "variance": kind,
                    "abc_class": cls, "tolerance": tol, "within_tolerance": within,
                    "reason": line.get("reason") or "", "moved_since": moved,
                    "status_changed": status_changed, "recounted": by_another,
                    "left_alone": alone})
    # A find is said the same way whichever list it came from: where it was counted
    # (`found_at` — the move's destination and the sheet's location) and where the
    # system had it then (`system_location`). A LISTED line the system had elsewhere
    # when counted is a find too; read from `found_at` alone it was never moved, and
    # the sheet printed a blank location and the snapshot's "had it at" (round 2).
    finds = [v for v in out if v["variance"] == "FOUND_HERE"]
    if finds:
        from Tracker.models import StorageLocation
        ids = {_place(v) for v in finds} | {_at_count(v).get("location_id") for v in finds}
        names = {str(i): n for i, n in StorageLocation.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=count.tenant, pk__in={i for i in ids if i}).values_list("id", "name")}
        for v in finds:
            had = _at_count(v).get("location_id")
            v["found_at"] = _place(v)
            v["system_location"] = names.get(had or "") or v.get("system_location") or ""
    return out


def outside_tolerance(count) -> list[dict]:
    """The differences beyond their class's tolerance — the ones a recount is for."""
    return [v for v in variances(count) if not v["within_tolerance"] and not v["left_alone"]]


def _line_key(v) -> str:
    return f"{v['kind']}:{v['id']}"


def apply_count(count, user, note: str = "", reasons: dict | None = None):
    """Correct UQMES from a submitted count. Lots: quantity moved by the difference
    counted — applied to what's left *now*, so anything drawn while the count was open
    isn't undone — and anything found moved to where it was found. Units: found ones are
    moved there; missing ones are only reported (and wait on the missing-units list).

    Every difference needs a reason code (`reasons`: {"LOT:<id>"/"PART:<id>": code}).
    Lines outside their class's tolerance are usually sent back for a recount; a lead
    applying them anyway also says why (`note`, kept on the count) — warned, not blocked
    (user decision 2026-11-04)."""
    from Tracker.models import MaterialLot, Parts, StorageLocation
    from Tracker.services.mes.locations import move_lot, move_parts
    from Tracker.services.mes.material_lot import adjust_quantity
    if count.status != "SUBMITTED":
        raise ValueError(f"{count.count_number} has to be submitted before it's applied.")
    note = (note or "").strip()
    reasons = reasons or {}
    every = variances(count)
    # A line whose lot or unit moved, or left countable stock, since it was counted is
    # left alone: nothing applied, no reason asked, not scored (rule 1). One such line
    # used to fail the whole apply (G) or need a reason for a change never made (I).
    left_alone = {_line_key(v): v for v in every if v["left_alone"]}
    diffs = [v for v in every if not v["left_alone"]]
    unreasoned = [v["label"] for v in diffs if reasons.get(_line_key(v)) not in REASON_CODES]
    if unreasoned:
        raise ValueError(f"Give each difference a reason ({', '.join(unreasoned[:5])}"
                         f"{' and more' if len(unreasoned) > 5 else ''}).")
    misses = [v for v in diffs if not v["within_tolerance"]]
    if misses and not note:
        raise ValueError(
            f"{len(misses)} line{'s are' if len(misses) != 1 else ' is'} outside tolerance — "
            "send the count back for a recount, or say why the difference is real.")
    why = f"Cycle count {count.count_number} of {count.scope_name}"
    places = {str(l.id): l for l in StorageLocation.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=count.tenant, pk__in={v.get("found_at") for v in diffs if v.get("found_at")})}
    with transaction.atomic():
        for v in diffs:
            to = places.get(v.get("found_at") or "") if v["variance"] == "FOUND_HERE" else None
            if v["kind"] == "LOT":
                lot = MaterialLot.objects.filter(tenant=count.tenant, pk=v["id"]).first()  # tenant-safe: explicit tenant filter
                if lot is None:
                    continue
                if v["variance"] == "FOUND_HERE" and to is not None and lot.location_id != to.id:
                    lot = move_lot(lot, to=to, user=user, reason=why)
                # The difference from the reading when counted, applied to what's left
                # now: what was drawn before the counter got there isn't taken off again
                # (D), and what's drawn since isn't undone (#8). A found line counted
                # before readings were kept, with none, is set to the count.
                if _at_count(v).get("qty") is None:
                    new = Decimal(str(v["counted"]))
                else:
                    new = max(Decimal("0"), lot.quantity_remaining + Decimal(str(v["difference"])))
                if new != lot.quantity_remaining:
                    adjust_quantity(lot, new_quantity=new, reason=why, user=user)
            elif v["variance"] == "FOUND_HERE" and to is not None:
                part = Parts.objects.filter(tenant=count.tenant, pk=v["id"]).first()  # tenant-safe: explicit tenant filter
                if part is not None:
                    move_parts(count.tenant, [part], to=to, user=user, reason=why)
        lines = list(count.lines)
        # Each counted line keeps the class and verdict it was applied under, so accuracy
        # history doesn't shift when an item's class or a class's tolerance changes later.
        from Tracker.services.mes.count_cadence import count_policy, line_classes
        policy = count_policy(count.tenant)
        classes = line_classes(count.tenant, lines)
        for line in lines:
            key = f"{line['kind']}:{line['id']}"
            code = reasons.get(key)
            if code in REASON_CODES:
                line["reason"] = code
            if key in left_alone:
                # Left alone, kept so the history says why — and not judged: accuracy
                # leaves it out.
                line["moved_since"] = left_alone[key]["moved_since"]
                line["status_changed"] = left_alone[key]["status_changed"]
                line["recounted"] = left_alone[key]["recounted"]
                continue
            if line.get("counted") is not None:
                cls = classes.get((line.get("kind"), str(line.get("id"))), "C")
                within, tol = _judged(line, cls, policy)
                line.update(abc_class=cls, within_tolerance=within, tolerance=tol)
        count.lines = lines
        count.status = "APPLIED"
        count.applied_by = _who(user)
        count.applied_at = timezone.now()
        count.apply_note = note
        count.save(update_fields=["lines", "status", "applied_by", "applied_at", "apply_note",
                                  "updated_at"])
    return count


# --- missing units: found again, or someone says what became of them -------------------

def missing_units(tenant) -> list[dict]:
    """Units a count didn't find, still unresolved — newest first. One stops being
    missing when it turns up (moved or placed since, or found in a later count), when it
    has left for good (scrapped, shipped…), or when someone resolves it with a note."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import CycleCount, Parts, RecordEdit

    rows = []
    for c in (CycleCount.objects.filter(tenant=tenant, status="APPLIED")  # tenant-safe: explicit tenant filter
              .select_related("location", "material", "part_type").order_by("-applied_at")):
        for line in c.lines or []:
            # Missing by the count's own reading: recorded here when counted, and not
            # found — not a unit already elsewhere, nor one left alone on apply.
            d = _difference(line) if line.get("kind") == "PART" else None
            if (d is not None and d[0] == "MISSING" and not line.get("chase")
                    and not line.get("moved_since") and not line.get("status_changed")
                    and not line.get("recounted")):
                rows.append((c, line))
    if not rows:
        return []
    ids = {l["id"] for _, l in rows}
    parts = {str(p.id): p for p in Parts.objects.filter(tenant=tenant, pk__in=ids)  # tenant-safe: explicit tenant filter
             .select_related("location")}
    part_ct = ContentType.objects.get_for_model(Parts)
    moved = {}
    for oid, at in (RecordEdit.objects.filter(tenant=tenant, content_type=part_ct,  # tenant-safe: explicit tenant filter
                                              object_id__in=ids, field_name="storage_location")
                    .values_list("object_id", "edited_at")):
        moved[str(oid)] = max(moved.get(str(oid), at), at)
    seen_later = {}
    for c in CycleCount.objects.filter(tenant=tenant, status="APPLIED"):  # tenant-safe: explicit tenant filter
        for line in c.lines or []:
            if line.get("kind") == "PART" and line.get("id") in ids and (line.get("counted") or 0) > 0:
                seen_later[line["id"]] = max(seen_later.get(line["id"], c.applied_at), c.applied_at)
    out = []
    for c, line in rows:
        p = parts.get(line["id"])
        if p is None or p.part_status in GONE:
            continue
        # Since it was counted missing (the line's reading), not since the count was
        # applied: a unit moved, or found by another count, while this one waited to be
        # applied turned up all the same (inventory hunt 2026-12-08 #14). A line counted
        # before readings were kept goes from the count's start.
        at = (line.get("at_count") or {}).get("at")
        since = parse_datetime(at) if at else c.created_at
        if moved.get(line["id"]) and moved[line["id"]] > since:
            continue
        if seen_later.get(line["id"]) and seen_later[line["id"]] > since:
            continue
        out.append({"count_id": c.id, "count_number": c.count_number, "scope": c.scope_name,
                    "applied_at": c.applied_at, "part_id": p.id, "serial": p.ERP_id,
                    "item": line.get("item") or "", "expected_at": line.get("system_location") or "",
                    "reason": line.get("reason") or "", "status": p.get_part_status_display()})
    return out


def resolve_missing(count, part_id, user, note: str):
    """Someone says what became of a unit a count didn't find — taking it off the
    missing list. The note stays on the count's line."""
    note = (note or "").strip()
    if not note:
        raise ValueError("Say what became of it.")
    lines = list(count.lines)
    line = next((l for l in lines if l.get("kind") == "PART" and l.get("id") == str(part_id)), None)
    if line is None:
        raise ValueError("That unit isn't on this count.")
    line["chase"] = {"by": getattr(user, "id", None),
                     "by_name": (user.get_full_name() or user.get_username()) if user else "",
                     "at": timezone.now().isoformat(), "note": note}
    count.lines = lines
    count.save(update_fields=["lines", "updated_at"])
    return count


# --- keying into Glovia ---------------------------------------------------------------

def to_key(tenant):
    """Applied counts whose differences haven't been marked keyed into the ERP yet."""
    from Tracker.models import CycleCount
    counts = (CycleCount.objects.filter(tenant=tenant, status="APPLIED", erp_keyed_at__isnull=True)  # tenant-safe: explicit tenant filter
              .select_related("location", "material", "part_type", "applied_by").order_by("applied_at"))
    return [c for c in counts if any(not v["left_alone"] for v in variances(c))]


def mark_keyed(counts, user) -> int:
    """Mark counts' differences as keyed into the ERP."""
    now = timezone.now()
    done = 0
    for c in counts:
        if c.status == "APPLIED" and c.erp_keyed_at is None:
            c.erp_keyed_at = now
            c.erp_keyed_by = _who(user)
            c.save(update_fields=["erp_keyed_at", "erp_keyed_by", "updated_at"])
            done += 1
    return done


COLUMNS = ["Count", "Location", "Lot / serial", "Item", "Unit", "Expected", "Counted", "Difference",
           "What", "Reason", "UQMES had it at", "Note"]
_WHAT = {"SHORT": "Short", "OVER": "Over", "MISSING": "Not found", "FOUND_HERE": "Found"}
_REASON = dict(REASONS)


def discrepancy_workbook(counts) -> bytes:
    """Counts' differences as one .xlsx, for keying into the stock register (Glovia).
    `counts` is one count or several."""
    from io import BytesIO
    from openpyxl import Workbook
    from Tracker.models import StorageLocation
    from Tracker.services.spreadsheet_safety import write_cell
    from Tracker.services.template_generator import HEADER_FILL, HEADER_FONT
    counts = counts if isinstance(counts, (list, tuple)) else [counts]
    wb = Workbook()
    ws = wb.active
    ws.title = "Differences"
    for c, name in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=1, column=c, value=name)
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        ws.column_dimensions[cell.column_letter].width = max(len(name), 12) + 2
    r = 2
    for count in counts:
        diffs = variances(count)
        names = {str(l.id): l.name for l in StorageLocation.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=count.tenant, pk__in={v.get("found_at") for v in diffs if v.get("found_at")})}
        for v in diffs:
            if v["left_alone"]:
                continue   # left alone when applied: nothing to key into the ERP
            where = (names.get(v.get("found_at") or "") if v["variance"] == "FOUND_HERE"
                     else v.get("system_location")) or ""
            row = [count.count_number, where, v["label"], v.get("item", ""), v.get("unit", ""),
                   v.get("expected"), v.get("counted"), v.get("difference"), _WHAT[v["variance"]],
                   _REASON.get(v.get("reason") or "", ""),
                   v.get("system_location") if v["variance"] == "FOUND_HERE" else "", v.get("note", "")]
            for c, value in enumerate(row, start=1):
                write_cell(ws, r, c, value)
            r += 1
    ws.freeze_panes = "A2"
    out = BytesIO()
    wb.save(out)
    return out.getvalue()
