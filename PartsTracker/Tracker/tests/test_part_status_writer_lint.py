"""A part's status is written, then everything it implies follows: one function,
services.mes.part_status.after_status_change (pattern search 12/17).

Each writer once did its own share of it — ending the visit, re-offering the lot, the
order cascade, the customer return — and each missed a part (a release back to stock
left its order open, a correction into stock stranded lot-mates). This fails on a
function outside part_status.py that writes `part_status` and doesn't call
after_status_change, unless it is listed below with why it's its own.
"""
import ast
import os

from django.test import SimpleTestCase

# "path:function" -> why it writes the status without after_status_change.
ALLOWED = {
    'services/mes/parts.py:advance_part_step':
        "the advance engine: moves its lot itself and runs the order cascade at the route end",
    'services/mes/parts.py:rollback_part_step':
        "a rollback: back to work at the previous step, its own visit opened",
    'services/mes/lifecycle.py:mark_part_started':
        "PENDING to IN_PROGRESS on Start Work: implies nothing",
    'services/mes/outside_process.py:send_parts_out':
        "out to the vendor: the visit stays open for the return",
    'services/mes/outside_process.py:receive_parts_back':
        "back for the return inspection: the visit stays open",
    'services/mes/outside_process.py:accept_return':
        "back at work, then advanced by the engine",
    'services/mes/work_order.py:split_work_order':
        "a rework split restarts the unit PENDING and places it (place_part_at_step)",
    'services/mes/shipping.py:void_shipment':
        "a shipment voided: put_back_to_work, or back in stock as it was",
    'services/qms/disposition.py:_undo_part_effect':
        "a correction restores the status its decision found; put_back_to_work follows",
}

SCOPES = ('services', 'viewsets', 'serializers')
HOME = 'services/mes/part_status.py'


def _writers():
    root = os.path.join(os.path.dirname(__file__), '..')
    for scope in SCOPES:
        for dirpath, _, files in os.walk(os.path.join(root, scope)):
            for fn in files:
                if not fn.endswith('.py'):
                    continue
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, root).replace(os.sep, '/')
                if rel == HOME:
                    continue
                with open(path, encoding='utf-8') as fh:
                    tree = ast.parse(fh.read())
                for node in ast.walk(tree):
                    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    writes = calls = False
                    for sub in ast.walk(node):
                        if isinstance(sub, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                            targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
                            writes |= any(isinstance(t, ast.Attribute) and t.attr == 'part_status'
                                          for t in targets)
                        elif isinstance(sub, ast.Call):
                            f = sub.func
                            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, 'id', '')
                            calls |= name == 'after_status_change'
                    if writes:
                        yield f"{rel}:{node.name}", calls


class PartStatusWriterLintTests(SimpleTestCase):

    def test_a_status_writer_takes_after_status_change(self):
        found = sorted({key for key, calls in _writers() if not calls and key not in ALLOWED})
        self.assertFalse(found, (
            "A part's status written without what it implies. Call "
            "services.mes.part_status.after_status_change after the save, or list the "
            "function in ALLOWED with why it is its own:\n  " + "\n  ".join(found)))

    def test_no_stale_allowed_entries(self):
        live = {key for key, _ in _writers()}
        self.assertFalse(sorted(set(ALLOWED) - live), "ALLOWED names a function that no longer writes")
