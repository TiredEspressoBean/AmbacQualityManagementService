"""Count, or remove, rows in tables without a tenant column whose parent row is gone.

    python manage.py purge_dangling_rows            # counts only
    python manage.py purge_dangling_rows --apply    # applies each FK's on_delete

Such rows were left by demo reseeds before the wipe swept them (seed_demo deletes with
FK enforcement off). Cross-tenant by nature: a dangling row has no live parent to say
whose it was.
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from Tracker.services.core.dangling_rows import (
    count_dangling, dangling_refs, fix_dangling, untenanted_models)


class Command(BaseCommand):
    help = "Count (default) or remove rows whose parent row no longer exists."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help="Delete / null the dangling rows instead of counting them.")

    def handle(self, *args, **options):
        models = untenanted_models(exclude={'Tenant'})
        counts = count_dangling(models)
        for label, n in sorted(counts.items()):
            self.stdout.write(f"  {label}: {n}")
        if not counts:
            self.stdout.write(self.style.SUCCESS("No dangling rows."))
            return
        if not options['apply']:
            self.stdout.write("Counted only; run with --apply to remove them.")
            return
        with transaction.atomic():
            changed = fix_dangling(lambda: [r for m in models for r in dangling_refs(m)])
        self.stdout.write(self.style.SUCCESS(f"Removed or nulled {changed} row(s)."))
