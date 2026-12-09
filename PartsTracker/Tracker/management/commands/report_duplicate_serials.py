"""Report part serials (Parts.ERP_id) used more than once within a tenant. Read-only.

Serials are unique by intent (user ruling 2026-12-08), but nothing enforces it in the
database yet: Add Parts after a split could recreate one. Before a unique constraint can
ship, prod has to have none — a migration adding one would fail the deploy. Run this to
see. It changes nothing.

    python manage.py report_duplicate_serials [--tenant <slug>] [--include-archived]
"""
from django.core.management.base import BaseCommand
from django.db.models import Count


class Command(BaseCommand):
    help = "Report part serials used more than once within a tenant (read-only)."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", help="Only this tenant (its slug).")
        parser.add_argument("--include-archived", action="store_true",
                            help="Count deleted (archived) parts too.")

    def handle(self, *args, **options):
        from Tracker.models import Parts, Tenant

        tenants = Tenant.objects.all().order_by("slug")
        if options.get("tenant"):
            tenants = tenants.filter(slug=options["tenant"])
        total = 0
        for tenant in tenants:
            rows = Parts.unscoped.filter(tenant=tenant)  # tenant-safe: explicit tenant filter; CLI report across tenants
            if not options.get("include_archived"):
                rows = rows.filter(archived=False)
            dupes = (rows.values("ERP_id").annotate(n=Count("id")).filter(n__gt=1)
                     .order_by("ERP_id"))
            if not dupes:
                continue
            self.stdout.write(f"{tenant.slug}: {len(dupes)} serial(s) used more than once")
            for d in dupes:
                owners = (rows.filter(ERP_id=d["ERP_id"])
                          .values_list("work_order__ERP_id", "part_status", "archived"))
                where = "; ".join(f"{wo or '(no order)'} {status}{' archived' if arch else ''}"
                                  for wo, status, arch in owners)
                self.stdout.write(f"  {d['ERP_id']} x{d['n']}: {where}")
            total += len(dupes)
        self.stdout.write(f"{total} duplicate serial(s) in total." if total
                          else "No duplicate serials.")
