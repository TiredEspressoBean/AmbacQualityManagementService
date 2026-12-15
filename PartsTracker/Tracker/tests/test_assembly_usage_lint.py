"""What is fitted where changes only through the install and remove services
(services/mes/assembly_usage.py) — shop-floor round 3, c.

The generic endpoint created usages behind the install's refusals (a scrapped part,
another core's reserved one) and its status move. This fails on a usage created, or
marked removed, anywhere else, so the next back door is caught when it's written.
Fixtures (tests, seeds) build rows directly and are left alone.
"""
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[1]           # Tracker/
HOME = ROOT / "services" / "mes" / "assembly_usage.py"
SKIP_DIRS = {"tests", "migrations", "management", "__pycache__"}
WRITES = re.compile(r"AssemblyUsage\.(?:objects|unscoped|all_tenants)\.(?:create|bulk_create)\("
                    r"|\.removed_at\s*=(?!=)")


class AssemblyUsageWritesLintTests(SimpleTestCase):

    def test_usages_are_written_only_by_the_install_and_remove_services(self):
        out = []
        for path in ROOT.rglob("*.py"):
            if path == HOME or SKIP_DIRS & set(path.relative_to(ROOT).parts):
                continue
            for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if WRITES.search(line):
                    out.append(f"{path.relative_to(ROOT).as_posix()}:{no}: {line.strip()}")
        self.assertEqual(out, [], "fit through install_assembly_usage and take out through "
                                  "remove_assembly_usage")
