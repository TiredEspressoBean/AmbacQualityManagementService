"""Every board edit is recorded for Undo. The single pin wrote the task in the viewset
and skipped record_edit, so Undo reversed an older edit instead. Two checks:

- manual_move.py: a public function that saves a ScheduledTask records the edit first
  (edits.record_edit, or _record_by_schedule for a multi-selection). Private helpers are
  called from the recording ones;
- the scheduled-task viewset writes nothing itself (no .save(), no .update()): its
  actions call manual_move.
"""
import ast
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[1]
TASK_FIELDS = {"start_time", "end_time", "is_pinned", "machine", "machine_id",
               "assigned_operator", "operator_pinned"}


def _calls(node, name):
    return any(isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", None)) == name
               for n in ast.walk(node))


def _saves_task_fields(node) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "save":
            for kw in n.keywords:
                if kw.arg == "update_fields" and isinstance(kw.value, (ast.List, ast.Tuple)):
                    if {e.value for e in kw.value.elts if isinstance(e, ast.Constant)} & TASK_FIELDS:
                        return True
    return False


def offences() -> list[str]:
    out = []
    tree = ast.parse((ROOT / "services/scheduling/manual_move.py").read_text(encoding="utf-8"))
    for fn in tree.body:
        if (isinstance(fn, ast.FunctionDef) and not fn.name.startswith("_") and _saves_task_fields(fn)
                and not (_calls(fn, "record_edit") or _calls(fn, "_record_by_schedule"))):
            out.append(f"services/scheduling/manual_move.py:{fn.lineno}: {fn.name} writes tasks without recording")
    tree = ast.parse((ROOT / "viewsets/scheduling.py").read_text(encoding="utf-8"))
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == "ScheduledTaskViewSet":
            for n in ast.walk(cls):
                if isinstance(n, ast.Call) and getattr(n.func, "attr", None) in ("save", "update", "bulk_update"):
                    out.append(f"viewsets/scheduling.py:{n.lineno}: the task viewset writes directly")
    return out


class BoardEditLintTests(SimpleTestCase):

    def test_every_board_edit_is_recorded(self):
        self.assertEqual(offences(), [],
                         "write tasks through a manual_move service that calls record_edit "
                         "before saving")
