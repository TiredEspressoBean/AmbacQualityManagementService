"""
Management command to reset the demo tenant to a fresh state.

Usage:
    python manage.py reset_demo

    # Skip confirmation:
    python manage.py reset_demo --yes

The one way a demo is reset: services/core/demo_regenerate.regenerate_demo_data — the
demo tenant's own data wiped and reseeded (seed_demo), every other tenant untouched —
then the tenant's last reset timestamp is stamped.
"""

from django.core.management.base import BaseCommand, CommandError
from django.conf import settings
from django.utils import timezone


class Command(BaseCommand):
    help = 'Reset demo tenant to fresh state with demo data'

    def add_arguments(self, parser):
        parser.add_argument(
            '--slug',
            type=str,
            help='Demo tenant slug (default: from DEMO_TENANT_SLUG setting)',
        )
        parser.add_argument(
            '--yes', '-y',
            action='store_true',
            help='Skip confirmation prompt',
        )

    def handle(self, *args, **options):
        from Tracker.models import Tenant
        from Tracker.services.core.demo_regenerate import (
            DemoRegenerationRefused, regenerate_demo_data)

        slug = options['slug'] or getattr(settings, 'DEMO_TENANT_SLUG', 'demo')
        try:
            tenant = Tenant.objects.get(slug=slug)
        except Tenant.DoesNotExist:
            raise CommandError(
                f'Demo tenant "{slug}" not found. '
                f'Run: python manage.py setup_tenant --slug {slug} --demo --admin-email demo@example.com'
            )
        if not tenant.is_demo:
            raise CommandError(f'Tenant "{slug}" is not marked as a demo tenant.')

        if not options['yes']:
            self.stdout.write(
                self.style.WARNING(f'This will DELETE all data in tenant "{tenant.name}" ({tenant.slug})!')
            )
            confirm = input('Type "yes" to confirm: ')
            if confirm.lower() != 'yes':
                self.stdout.write('Aborted.')
                return

        self.stdout.write(f'Resetting demo tenant: {tenant.name} ({tenant.slug})')
        try:
            regenerate_demo_data(tenant, acting_user=None)
        except DemoRegenerationRefused as e:
            raise CommandError(str(e))

        tenant.refresh_from_db()
        tenant.settings['last_reset_at'] = timezone.now().isoformat()
        tenant.save(update_fields=['settings'])

        self.stdout.write(self.style.SUCCESS('Demo reset complete!'))
        self.stdout.write(f'  Tenant: {tenant.slug}')
        self.stdout.write(f'  Reset at: {tenant.settings["last_reset_at"]}')
