"""The platform superuser the seed commands can create — only when asked.

Never from an in-app path (demo regenerate / reset run seed_demo): a superuser with a
known password must not appear because someone pressed a button. A seed command
creates it only with --create-platform-admin, with its password from the
PLATFORM_ADMIN_PASSWORD environment variable — never a default.
"""
import os

from django.core.management.base import CommandError

PLATFORM_ADMIN_EMAIL = 'admin@ambac.local'
FLAG = '--create-platform-admin'


def add_platform_admin_argument(parser):
    parser.add_argument(
        FLAG, action='store_true', dest='create_platform_admin',
        help=f"Create the platform superuser {PLATFORM_ADMIN_EMAIL} if missing; its password "
             "comes from the PLATFORM_ADMIN_PASSWORD environment variable.")


def ensure_platform_admin(stdout) -> None:
    from django.contrib.auth import get_user_model
    password = os.environ.get('PLATFORM_ADMIN_PASSWORD', '')
    if len(password) < 12 or password == 'admin':
        raise CommandError("Set PLATFORM_ADMIN_PASSWORD (12+ characters) to create the platform admin.")
    admin, created = get_user_model().objects.get_or_create(
        email__iexact=PLATFORM_ADMIN_EMAIL,   # one account per email, any case
        defaults={'email': PLATFORM_ADMIN_EMAIL, 'username': PLATFORM_ADMIN_EMAIL,
                  'first_name': 'Platform', 'last_name': 'Admin',
                  'is_superuser': True, 'is_staff': True, 'tenant': None})
    if created:
        admin.set_password(password)
        admin.save()
        stdout.write(f"  Created platform admin: {PLATFORM_ADMIN_EMAIL}")
