"""No raw-id fallback in planning and scheduling: `names.get(k, k)` hands back the key
itself — a UUID or model id — when the name is missing (an archived work centre, say).
Used as a response dict key, it broke the release queue with a 500; in text it prints an
id. The fallback is `str(k)` (or a real label). Narrow on purpose: `.get(x, x)` with the
same name on both sides, in the two packages that build these responses."""
import ast
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("services/planning", "services/scheduling")


def offences() -> list[str]:
    out = []
    for pkg in PACKAGES:
        for path in sorted((ROOT / pkg).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "get" and len(node.args) == 2
                        and isinstance(node.args[0], ast.Name) and isinstance(node.args[1], ast.Name)
                        and node.args[0].id == node.args[1].id):
                    out.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
    return out


class RawIdFallbackLintTests(SimpleTestCase):

    def test_no_get_falling_back_to_its_own_key(self):
        self.assertEqual(offences(), [],
                         "fall back to str(key) or a label, not the raw key (a UUID breaks "
                         "a response dict and prints an id)")

    def test_the_check_sees_the_shape(self):
        tree = ast.parse("x = {names.get(k, k): 1 for k in keys}")
        call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call))
        self.assertEqual((call.args[0].id, call.args[1].id), ("k", "k"))
