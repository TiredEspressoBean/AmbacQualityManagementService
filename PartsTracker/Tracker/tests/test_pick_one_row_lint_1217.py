"""Batch 61 — picking one row (2026-12-17). "The" BOM, "the" active schedule, "the"
sampling rule set, "the" production machine: each was picked several ways, some with no
order at all, so which row came back was the database's choice. Each now has one home;
these fail on a pick written another way.

A. `.first()` on a model with no Meta ordering, with no `order_by` and not filtered to
   one row by a unique key — an arbitrary row. A real one-off goes in ALLOWED with why.
B. A RELEASED-BOM lookup outside BOMQuerySet.in_force.
C. An active-schedule read outside ScheduleResultQuerySet.in_force.
"""
import ast
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[1]           # Tracker/
SKIP_DIRS = {"tests", "migrations", "management", "__pycache__"}


def _files():
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts):
            continue
        yield rel.as_posix(), path.read_text(encoding="utf-8")


# (path, fragment of the line) -> why the row is one row, or any row will do.
ALLOWED_A = {
    ("services/training.py", "TrainingRequirement.objects.filter(**lookup).first()"):
        "an upsert keyed by the caller's natural key",
    ("viewsets/core.py", "Documents.all_tenants.filter(file=norm).first()"):
        "a stored file path names one document",
    ("viewsets/core.py", "ThreeDModel.all_tenants.filter(file=norm).first()"):
        "a stored file path names one model",
    ("viewsets/mes_lite.py", "User.objects.filter(email=email).first()"): "an account's email is unique",
    ("services/core/second_person.py", "User.objects.filter(email__iexact=email, tenant=tenant).first()"):
        "an account's email is unique",
    ("services/core/user_reconcile.py", "User.objects.filter(tenant=tenant, email__iexact=email).first()"):
        "an account's email is unique",
    ("services/core/documents.py", "existing = DocumentLink.objects.filter("):
        "one link per (document, object) — this revives it",
    ("services/dwi/substep_sampling.py", "ruleset = (SamplingRuleSet.objects.filter("):
        "one substep-origin rule set per step",
    ("services/life_tracking/life_tracking.py", "old = LifeTracking.objects.filter("):
        "one tracking per (object, definition)",
    ("services/mes/processes.py", "existing_draft = Processes.all_tenants.filter("):
        "one draft per version chain (a second is refused)",
}


def _unordered_models():
    from django.apps import apps
    from django.db import models as djm
    out = {}
    for m in apps.get_app_config("Tracker").get_models():
        if m._meta.ordering:
            continue
        keys = [{f.name} for f in m._meta.concrete_fields if f.unique or f.primary_key]
        keys += [{"pk"}, {"id"}]
        keys += [{f.name} for f in m._meta.concrete_fields if isinstance(f, djm.OneToOneField)]
        keys += [set(c.fields) for c in m._meta.constraints if getattr(c, "fields", None)]
        keys += [set(u) for u in m._meta.unique_together]
        out[m.__name__] = [k - {"tenant"} or {"tenant"} for k in keys]
    return out


def _root(node, models):
    """(model name, [calls]) for a `Model.objects…` chain ending at `node`."""
    calls = []
    while True:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            calls.append(node)
            node = node.func.value
        elif isinstance(node, ast.Attribute):
            if (isinstance(node.value, ast.Name) and node.value.id in models
                    and node.attr in ("objects", "unscoped", "all_tenants")):
                return node.value.id, calls
            node = node.value
        else:
            return None, calls


ORDERED_BY = {"order_by", "latest", "earliest", "in_force", "active_current", "for_object"}


class PickOneRowLintTests(SimpleTestCase):

    def test_a_first_is_ordered_or_unique(self):
        models = _unordered_models()
        found = []
        for rel, text in _files():
            lines = text.splitlines()
            for n in ast.walk(ast.parse(text)):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "first" and not n.args):
                    continue
                model, calls = _root(n.func.value, models)
                if model is None:
                    continue
                if ORDERED_BY & {c.func.attr for c in calls}:
                    continue
                keys = set()
                for c in calls:
                    for k in c.keywords:
                        if not k.arg:
                            continue
                        base = k.arg[:-len("__iexact")] if k.arg.endswith("__iexact") else k.arg
                        if "__" in base:
                            continue
                        keys.add(base[:-3] if base.endswith("_id") else base)
                if any(ks and ks <= keys for ks in models[model]):
                    continue
                line = lines[n.lineno - 1]
                start = lines[min(n.lineno, n.func.value.lineno) - 1]
                if any(r == rel and (frag in line or frag in start) for (r, frag) in ALLOWED_A):
                    continue
                found.append(f"{rel}:{n.lineno}: {model}: {line.strip()}")
        self.assertFalse(found, (
            "`.first()` on an unordered model, not filtered to one row — the database picks. "
            "Order it, use the row's home (in_force, primary_ruleset, production_link…), or "
            "add it to ALLOWED_A with why:\n  " + "\n  ".join(found)))

    def test_b_released_bom_is_in_force(self):
        root = re.compile(r"BOM\.(?:objects|unscoped|all_tenants)\b")
        found = []
        for rel, text in _files():
            if rel == "models/mes_standard.py":
                continue   # the home
            for m in root.finditer(text):
                stmt = text[m.start():m.start() + 400].split("\n\n")[0]
                if ".in_force(" in stmt[:60]:
                    continue   # through the home
                if re.search(r"\.filter\([^)]*status\s*=\s*['\"]RELEASED['\"]", stmt):
                    n = text.count("\n", 0, m.start()) + 1
                    found.append(f"{rel}:{n}: {text.splitlines()[n - 1].strip()}")
        self.assertFalse(found, "A released-BOM lookup by hand — use BOM.objects…in_force(bom_type):\n  "
                         + "\n  ".join(found))

    def test_c_active_schedule_is_in_force(self):
        reads = re.compile(r"ScheduleResult\.(?:objects|unscoped|all_tenants)\.filter\([^)]*is_active=True"
                           r"|schedule__is_active=True")
        found = []
        for rel, text in _files():
            if rel == "models/scheduling.py":
                continue
            for m in reads.finditer(text):
                tail = text[m.end():m.end() + 200]
                if ".update(" in tail.split("\n\n")[0]:
                    continue   # a write to the active one (deactivate / mark stale)
                n = text.count("\n", 0, m.start()) + 1
                found.append(f"{rel}:{n}: {text.splitlines()[n - 1].strip()}")
        self.assertFalse(found, "An active-schedule read by hand — use "
                         "ScheduleResult.objects…in_force():\n  " + "\n  ".join(found))
