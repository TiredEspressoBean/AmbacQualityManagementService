"""A CP-SAT solve is checked before its answer is read or written. A solve that finds
nothing (INFEASIBLE, UNKNOWN) reads 0 from every variable: Dispatch took that as "nobody
assigned" and cleared every operator on the board. So every file that calls `.Solve(`
keeps its result and compares it with OPTIMAL / FEASIBLE. File-level on purpose: the
solver checks status in one function and reads values in others."""
import ast
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[1]


def offences() -> list[str]:
    out = []
    for path in sorted((ROOT / "services").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if ".Solve(" not in text:
            continue
        tree = ast.parse(text)
        bare = [n.lineno for n in ast.walk(tree)
                if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
                and isinstance(n.value.func, ast.Attribute) and n.value.func.attr == "Solve"]
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        rel = path.relative_to(ROOT).as_posix()
        out += [f"{rel}:{line}: Solve() result discarded" for line in bare]
        if not {"OPTIMAL", "FEASIBLE"} <= names:
            out.append(f"{rel}: no OPTIMAL/FEASIBLE check")
    return out


class SolverStatusLintTests(SimpleTestCase):

    def test_every_solve_is_checked_before_its_answer_is_used(self):
        self.assertEqual(offences(), [],
                         "keep Solve()'s status and check it is OPTIMAL or FEASIBLE before "
                         "reading values or writing anything")
