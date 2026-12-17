"""A work order ends one way: services.mes.work_order.end_work_order (pattern search
12/17) — its picks released, an open hold cleared, its customer order completed if
last. A cancel and the parts cascade each ended the order their own way and left its
hold open (the hourly scan kept raising workorder.held). This fails on
`workorder_status` set to COMPLETED / CANCELLED (assigned, or by `.update()`) anywhere
else in the backend, unless listed below with why.
"""
import ast
import os

from django.test import SimpleTestCase

ENDS = {'COMPLETED', 'CANCELLED'}
SCOPES = ('services', 'viewsets', 'serializers', 'signals.py', 'tasks.py')
# "path:function" -> why it ends an order itself.
ALLOWED: dict[str, str] = {}


def _is_end(value) -> bool:
    return ((isinstance(value, ast.Attribute) and value.attr in ENDS)
            or (isinstance(value, ast.Constant) and value.value in ENDS))


def _enders():
    root = os.path.join(os.path.dirname(__file__), '..')
    for scope in SCOPES:
        base = os.path.join(root, scope)
        paths = ([base] if scope.endswith('.py') else
                 [os.path.join(d, f) for d, _, fs in os.walk(base) for f in fs if f.endswith('.py')])
        for path in paths:
            rel = os.path.relpath(path, root).replace(os.sep, '/')
            with open(path, encoding='utf-8') as fh:
                tree = ast.parse(fh.read())
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(fn):
                    assigned = (isinstance(node, ast.Assign) and _is_end(node.value)
                                and any(isinstance(t, ast.Attribute) and t.attr == 'workorder_status'
                                        for t in node.targets))
                    updated = (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                               and node.func.attr == 'update'
                               and any(k.arg == 'workorder_status' and _is_end(k.value)
                                       for k in node.keywords))
                    if assigned or updated:
                        yield f"{rel}:{fn.name}:{node.lineno}", f"{rel}:{fn.name}"


class WorkOrderEndLintTests(SimpleTestCase):

    def test_a_work_order_ends_through_end_work_order(self):
        found = [where for where, key in _enders() if key not in ALLOWED]
        self.assertFalse(found, (
            "A work order ended by hand. Use services.mes.work_order.end_work_order "
            "(picks, hold, order cascade), or list the function in ALLOWED with why:\n  "
            + "\n  ".join(found)))
