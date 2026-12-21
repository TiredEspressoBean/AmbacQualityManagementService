"""The status-list lint engine (batch 59, 2026-12-17): an AST walk, not a regex.

The regex part-status lint caught 2 of 11 hand copies in the 12/17 pilot: it saw
`part_status in (...)` and `PartsStatus.X, PartsStatus.Y`, and missed a module constant
of codes, a list compared through another name (`status_val in (...)`), a set built by
arithmetic on the table (`DISCARDED | {COMPLETED}`), and lists split over lines.

A FAMILY is one status field's codes (part statuses, work-order statuses, order
statuses) with the module that holds its meanings. A literal tuple / list / set of two or
more codes belongs to a family when
  (a) it is compared or filtered against one of the family's fields
      (`x.workorder_status in (...)`, `workorder_status__in=[...]`, `r['part_status']`),
      directly or through a module-level constant;
  (b) it holds a code only that family uses — computed from every choice field in the
      app, so a code shared with another enum (COMPLETED, ON_HOLD…) attributes nothing
      alone; or
  (c) it is built from the family enum's members (`WorkOrderStatus.X, WorkOrderStatus.Y`).
Also flagged: set arithmetic on the family's meaning module outside it
(`status_meaning.DISCARDED | {...}`) — a derivation belongs in the table, named.
Dict maps (codes to labels or colours) are skipped. Not used by tests themselves: a
helper module, so the loader collects nothing from it.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]           # Tracker/
SKIP_DIRS = {"tests", "migrations", "management", "__pycache__"}
CODE = re.compile(r"[A-Z][A-Z0-9_]*$")


@dataclass(frozen=True)
class Family:
    name: str
    codes: frozenset            # every code of the field
    fields: frozenset           # field names read against (incl. lookups' last part)
    enum_names: frozenset       # the TextChoices class name(s) and local aliases
    homes: frozenset            # Tracker-relative paths holding the meanings
    meaning_module: str         # dotted, e.g. 'Tracker.models.part_status_meaning'
    allowed: dict = field(default_factory=dict)   # (path, line fragment) -> why
    specific: frozenset = frozenset()
    # For a family whose field name is shared (`status`): a regex on what the field is
    # read off (`lot.status`, `lots.filter(status__in=…)`, MaterialLot.objects…) or on a
    # module constant's name (`HELD_LOT_STATUSES`) that marks the family's context.
    owner_hint: str = ""


def all_choice_codes() -> dict:
    """{(model label, field name): frozenset(codes)} for every choice field in Tracker."""
    from django.apps import apps
    out = {}
    for model in apps.get_app_config("Tracker").get_models():
        for f in model._meta.get_fields():
            choices = getattr(f, "choices", None)
            if choices:
                codes = {c for c, _ in choices if isinstance(c, str) and CODE.match(c)}
                if codes:
                    out[(model._meta.label, f.name)] = frozenset(codes)
    return out


def with_specific(family: Family, own_keys: set) -> Family:
    """`family` with the codes no other choice field in the app uses."""
    others = set()
    for key, codes in all_choice_codes().items():
        if key not in own_keys:
            others |= codes
    return Family(**{**family.__dict__, "specific": frozenset(family.codes - others)})


def _app_files():
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts):
            continue
        yield rel.as_posix(), path.read_text(encoding="utf-8")


def _codes(node, family: Family):
    """(codes, from_enum) of a literal of 2+ codes, or None."""
    if not isinstance(node, (ast.Tuple, ast.List, ast.Set)) or len(node.elts) < 2:
        return None
    codes, from_enum = set(), True
    for e in node.elts:
        if isinstance(e, ast.Constant) and isinstance(e.value, str) and CODE.match(e.value):
            codes.add(e.value)
            from_enum = False
        elif (isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name)
              and e.value.id in family.enum_names and CODE.match(e.attr)):
            codes.add(e.attr)
        else:
            return None
    return codes, from_enum


def _field_of(node) -> str | None:
    """The field a comparison's left side reads: `x.f`, `f`, `r['f']`."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return str(node.slice.value).split("__")[-1]
    return None


def offences_in_source(rel: str, text: str, family: Family) -> list[str]:
    """Hand-written lists of `family`'s codes in one file, as 'path:line: source'."""
    if rel in family.homes:
        return []
    tree = ast.parse(text)
    lines = text.splitlines()
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    constants = {}   # module-level NAME = literal
    for stmt in tree.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for t in targets:
                if isinstance(t, ast.Name) and stmt.value is not None:
                    constants[t.id] = stmt.value

    # How this file names the meaning module and the sets it imports from it.
    pkg, _, mod = family.meaning_module.rpartition(".")
    module_aliases, set_names = set(), set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        # `from Tracker.models import X as Y` / `from . import X` name the module;
        # `from Tracker.models.X import S` / `from .X import S` name its sets.
        names_module = node.module == pkg or (node.level and node.module is None)
        from_module = node.module is not None and (
            node.module == family.meaning_module or node.module.split(".")[-1] == mod)
        for a in node.names:
            if names_module and a.name == mod:
                module_aliases.add(a.asname or a.name)
            elif from_module:
                set_names.add(a.asname or a.name)

    def is_meaning_set(side):
        if isinstance(side, ast.Attribute) and isinstance(side.value, ast.Name):
            return side.value.id in module_aliases
        return isinstance(side, ast.Name) and side.id in set_names

    hits: set[int] = set()

    def literal_hit(node, in_field_context):
        got = _codes(node, family)
        parent = parents.get(node)
        if got is None or isinstance(parent, ast.Dict):
            return
        if isinstance(parent, ast.Assign) and isinstance(parents.get(parent), ast.ClassDef):
            return   # a choices member, `RFI = 'RFI', 'RFI'`: code and label
        codes, from_enum = got
        if not codes <= family.codes:
            return
        if in_field_context or codes & family.specific or from_enum:
            hits.add(node.lineno)

    def field_value(value):
        if isinstance(value, ast.Name) and value.id in constants:
            literal_hit(constants[value.id], True)
        else:
            literal_hit(value, True)

    hint = re.compile(family.owner_hint, re.I) if family.owner_hint else None

    def owned(expr) -> bool:
        return bool(hint and hint.search(ast.unparse(expr)))

    def status_off_owner(left) -> bool:
        return isinstance(left, ast.Attribute) and left.attr == "status" and owned(left.value)

    def kw_on_owner(kw) -> bool:
        call = parents.get(kw)
        return (kw.arg == "status__in" and isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute) and owned(call.func.value))

    if hint:
        for name, value in constants.items():
            if hint.search(name):
                literal_hit(value, True)

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and any(isinstance(o, (ast.In, ast.NotIn))
                                                 for o in node.ops):
            if _field_of(node.left) in family.fields or status_off_owner(node.left):
                for comp in node.comparators:
                    field_value(comp)
        elif isinstance(node, ast.keyword) and node.arg and node.arg.endswith("__in"):
            if node.arg[:-4].split("__")[-1] in family.fields or kw_on_owner(node):
                field_value(node.value)
        elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            literal_hit(node, False)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitOr, ast.Sub, ast.BitAnd)):
            if is_meaning_set(node.left) or is_meaning_set(node.right):
                hits.add(node.lineno)

    out = []
    for no in sorted(hits):
        line = lines[no - 1]
        if any(r == rel and frag in line for (r, frag) in family.allowed):
            continue
        out.append(f"{rel}:{no}: {line.strip()}")
    return out


# --- the families -----------------------------------------------------------------------

def part_family() -> Family:
    from Tracker.models import PartsStatus
    return with_specific(Family(
        name="part status",
        codes=frozenset(c for c, _ in PartsStatus.choices),
        # The unit's status, the one it held before a quarantine, a route's end.
        # Generic locals (`status_val`, `new_status`) aren't fields: other models use them
        # too. A list read through one is caught by its part-only codes instead.
        fields=frozenset({"part_status", "status_before_quarantine", "terminal_status"}),
        enum_names=frozenset({"PartsStatus", "S"}),
        homes=frozenset({"models/part_status_meaning.py"}),
        meaning_module="Tracker.models.part_status_meaning",
        allowed={
            ("services/mes/part_status.py", "IMPORTABLE_STATUSES"):
                "the statuses an import may start a unit at — the import's own choice",
        },
    ), {("Tracker.Parts", "part_status"), ("Tracker.Parts", "status_before_quarantine"),
        ("Tracker.Steps", "terminal_status")})


def work_order_family() -> Family:
    from Tracker.models import WorkOrderStatus
    return with_specific(Family(
        name="work-order status",
        codes=frozenset(c for c, _ in WorkOrderStatus.choices),
        fields=frozenset({"workorder_status"}),
        enum_names=frozenset({"WorkOrderStatus"}),
        homes=frozenset({"models/order_status_meaning.py"}),
        meaning_module="Tracker.models.order_status_meaning",
    ), {("Tracker.WorkOrder", "workorder_status")})


def order_family() -> Family:
    from Tracker.models import OrdersStatus
    return with_specific(Family(
        name="order status",
        codes=frozenset(c for c, _ in OrdersStatus.choices),
        fields=frozenset({"order_status"}),
        enum_names=frozenset({"OrdersStatus"}),
        homes=frozenset({"models/order_status_meaning.py"}),
        meaning_module="Tracker.models.order_status_meaning",
    ), {("Tracker.Orders", "order_status")})


_LOT_TRANSITION = "a transition rule — the statuses this one action may start from"


def lot_family() -> Family:
    """Lots have no enum class and share `status` with other models: attributed by their
    own codes (ON_ORDER, AWAITING_INSPECTION, ACCEPTED, IN_USE, CONSUMED)."""
    from Tracker.models import MaterialLot
    codes = frozenset(c for c, _ in MaterialLot._meta.get_field("status").choices)
    return with_specific(Family(
        name="material-lot status",
        codes=codes,
        fields=frozenset({"held_from"}),   # the lot status a hold came from
        enum_names=frozenset(),
        homes=frozenset({"models/lot_status_meaning.py"}),
        meaning_module="Tracker.models.lot_status_meaning",
        allowed={
            ("services/mes/inventory.py", "FOLLOW_FROM"):
                "statuses a split-off piece follows its parent from — " + _LOT_TRANSITION,
            ("services/mes/inventory.py", 'if locked.status not in ("ACCEPTED", "SCRAPPED", "REJECTED")'):
                "statuses a piece may be put back from — " + _LOT_TRANSITION,
            ("services/mes/inventory.py", 'allowed_from=("RECEIVED", "AWAITING_INSPECTION", "ACCEPTED", "IN_USE")'):
                "statuses a lot may be quarantined from — " + _LOT_TRANSITION,
            ("services/mes/inventory.py", 'allowed_from=("AWAITING_INSPECTION", "QUARANTINE")'):
                "statuses a lot may be rejected at receiving from — " + _LOT_TRANSITION,
            ("services/mes/inventory.py", 'allowed_from=("ACCEPTED", "SCRAPPED", "REJECTED")'):
                "lot decisions a correction may reopen — " + _LOT_TRANSITION,
            ("services/qms/lot_reject.py", 'if lot.status not in ("AWAITING_INSPECTION", "QUARANTINE")'):
                "statuses a receiving reject may be recorded in — " + _LOT_TRANSITION,
            ("services/qms/receiving_inspection.py", "_MANUAL_HOLD_FROM"):
                "statuses a person may hold a lot from — " + _LOT_TRANSITION,
            ("services/qms/lot_reject.py", 'lot.status in ("REJECTED", "QUARANTINE")'):
                "statuses a lot disposition's decision acts from — " + _LOT_TRANSITION,
        },
        # A lot's `status` read off something named for it (lot, piece, MaterialLot…),
        # or a module constant named for lots: a list of shared codes there is a lot rule.
        owner_hint=r"lot|piece",
    ), {("Tracker.MaterialLot", "status"), ("Tracker.MaterialLot", "held_from")})


def core_family() -> Family:
    """Core stages share `status` with other models: attributed by the codes only cores
    use (IN_DISASSEMBLY, IN_REBUILD, REBUILT, DECLINED, HARVESTED…)."""
    from Tracker.models import Core
    return with_specific(Family(
        name="core stage",
        codes=frozenset(c for c, _ in Core._meta.get_field("status").choices),
        fields=frozenset(),
        enum_names=frozenset(),
        homes=frozenset({"models/core_stage_meaning.py"}),
        meaning_module="Tracker.models.core_stage_meaning",
    ), {("Tracker.Core", "status")})


def capa_family() -> Family:
    """CAPA statuses share every code with other enums: attributed by the enum's members
    and the computed status (the one every page shows). Its home is the model: the
    computed status, its SQL mirror, CAPA_ENDED_STATUSES, is_open and `.open()`."""
    from Tracker.models import CapaStatus
    return with_specific(Family(
        name="CAPA status",
        codes=frozenset(c for c, _ in CapaStatus.choices),
        fields=frozenset({"computed_status", "_computed_status", "_open_status"}),
        enum_names=frozenset({"CapaStatus"}),
        homes=frozenset({"models/qms.py"}),
        meaning_module="Tracker.models.qms",
    ), {("Tracker.CAPA", "status")})


def offences(family: Family) -> list[str]:
    out = []
    for rel, text in _app_files():
        out.extend(offences_in_source(rel, text, family))
    return out
