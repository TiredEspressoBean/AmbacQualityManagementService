"""
Demo user seeder with preset, deterministic users.

Creates the exact users specified in DEMO_DATA_SYSTEM.md for sales demos
and user training. All users have known credentials (password: demo123).

Users:
    - admin@demo.ambac.com (Alex Demo) - Tenant Admin
    - sarah.qa@demo.ambac.com (Sarah Chen) - QA Inspector
    - mike.ops@demo.ambac.com (Mike Rodriguez) - Operator
    - jennifer.mgr@demo.ambac.com (Jennifer Walsh) - Production Manager
    - dave.wilson@demo.ambac.com (Dave Wilson) - Operator (expired training demo)
    - casey.dual@demo.ambac.com (Casey Cross) - QA Inspector + Shift Lead
    - lisa.docs@demo.ambac.com (Lisa Park) - Document Controller
    - tom.bradley@midwestfleet.com (Tom Bradley) - Customer Portal
"""

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import TenantGroup, UserRole

from ..base import BaseSeeder

User = get_user_model()


# Preset demo users - covers ALL roles for comprehensive training
# Each training guide (docs/training/*.md) has a corresponding demo user
# NOTE: All enum values MUST be UPPERCASE to match model TextChoices
DEMO_USERS = [
    # === ADMIN ===
    {
        'email': 'admin@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Alex',
        'last_name': 'Demo',
        'role': 'Tenant Admin',
        'user_type': 'INTERNAL',  # UPPERCASE enum value
        # A customer's admin, not platform staff: is_staff grants cross-tenant read
        # access, which would let the Administrator track show powers a real tenant
        # admin doesn't have. The platform admin is seed_demo's own superuser.
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Admin training - full access, user management, configuration',
    },
    # === QA MANAGER ===
    {
        'email': 'maria.qa@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Maria',
        'last_name': 'Santos',
        'role': 'QA Manager',
        'user_type': 'INTERNAL',  # UPPERCASE enum value
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'QA Manager training - CAPA ownership, disposition approvals, SPC oversight',
    },
    # === QA INSPECTOR ===
    {
        'email': 'sarah.qa@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Sarah',
        'last_name': 'Chen',
        'role': 'QA Inspector',
        'user_type': 'INTERNAL',  # UPPERCASE enum value
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'QA Inspector training - inspections, quality reports, measurements',
    },
    # === PRODUCTION MANAGER ===
    {
        'email': 'jennifer.mgr@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Jennifer',
        'last_name': 'Walsh',
        'role': 'Production Manager',
        'user_type': 'INTERNAL',  # UPPERCASE enum value
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Production Manager training - oversight, scheduling, approvals',
    },
    # === PLANNER ===
    # Planner only: the Planner track walks as them, so it shows what a planner can
    # and can't see. Not shop-floor crew, so dispatch never gives them work.
    {
        'email': 'sam.plan@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Sam',
        'last_name': 'Okafor',
        'role': 'Planner',
        'user_type': 'INTERNAL',
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Planner training - release, promise, schedule, calendar',
    },
    # === ENGINEERING ===
    # Engineering only: the Engineering track walks as them, so it shows where
    # authoring stops and approving or releasing starts.
    {
        'email': 'jordan.eng@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Jordan',
        'last_name': 'Reyes',
        'role': 'Engineering',
        'user_type': 'INTERNAL',
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Engineering training - routings, change control, measurements, instructions',
    },
    # === PURCHASING ===
    # Purchasing only: the Purchasing track walks as them (suppliers, sourcing, SCARs).
    {
        'email': 'priya.buy@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Priya',
        'last_name': 'Nair',
        'role': 'Purchasing',
        # The shop's new hire: inside a training's "days to complete after joining".
        'joined_days_ago': 21,
        'user_type': 'INTERNAL',
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Purchasing training - suppliers, approved sources, supplier quality',
    },
    # === RECEIVING ===
    # Receiving only: the Receiving track walks as them (dock, inspection, cores in).
    {
        'email': 'luis.recv@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Luis',
        'last_name': 'Ortega',
        'role': 'Receiving',
        'user_type': 'INTERNAL',
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Receiving training - receive material and cores, incoming inspection',
    },
    # === SHIPPING ===
    # Shipping only: the Shipping track walks as them (pack, ship, outside process).
    {
        'email': 'rosa.ship@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Rosa',
        'last_name': 'Kim',
        'role': 'Shipping',
        'user_type': 'INTERNAL',
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Shipping training - shipments, packing, outside-process sends',
    },
    # === AUDITOR ===
    # Auditor only: read-only, so the Auditor track shows what an auditor can find and can't change.
    {
        'email': 'alex.audit@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Alex',
        'last_name': 'Morgan',
        'role': 'Auditor',
        'user_type': 'INTERNAL',
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Auditor training - records, traceability, read-only review',
    },
    # === OPERATORS ===
    # Ken is first on purpose: seeders that want "an operator" take operators[0], and
    # the work they leave open (the first-piece runs, the base demo's loads) is Ken's.
    # Mike's open work is only the Operator track's, so that track has one operator.
    {
        'email': 'ken.ops@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Ken',
        'last_name': 'Adebayo',
        'role': 'Operator',
        'user_type': 'INTERNAL',  # UPPERCASE enum value
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'The QA and lead tracks\' operator - first pieces, training override',
    },
    {
        'email': 'mike.ops@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Mike',
        'last_name': 'Rodriguez',
        'role': 'Operator',
        'user_type': 'INTERNAL',  # UPPERCASE enum value
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Operator training - step completion, measurements, work queue',
    },
    {
        'email': 'dave.wilson@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Dave',
        'last_name': 'Wilson',
        'role': 'Operator',
        'user_type': 'INTERNAL',  # UPPERCASE enum value
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Training compliance demo - EXPIRED certification blocks work',
    },
    # === MULTI-ROLE (QA Inspector + Shift Lead) ===
    # Tests the landing persona picker — a real-world overlap: a Shift Lead who
    # also inspects. Lands on QA Inspector by default (earlier in PERSONA_ORDER)
    # with the header switcher exposed for Shift Lead.
    {
        'email': 'casey.dual@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Casey',
        'last_name': 'Cross',
        'roles': ['QA Inspector', 'Shift Lead'],
        'user_type': 'INTERNAL',
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Multi-role persona-picker demo - Inspector by day, Shift Lead when covering',
    },
    # === DOCUMENT CONTROLLER ===
    {
        'email': 'lisa.docs@demo.ambac.com',
        'password': 'demo123',
        'first_name': 'Lisa',
        'last_name': 'Park',
        'role': 'Document Controller',
        'user_type': 'INTERNAL',  # UPPERCASE enum value
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': True,
        'purpose': 'Document Controller training - document management, revisions, approvals',
    },
    # === CUSTOMER PORTAL ===
    {
        'email': 'tom.bradley@midwestfleet.com',
        'password': 'demo123',
        'first_name': 'Tom',
        'last_name': 'Bradley',
        'role': 'Customer',
        'user_type': 'PORTAL',  # UPPERCASE enum value
        'is_staff': False,
        'is_active': True,
        'is_superuser': False,
        'citizenship': 'USA',
        'us_person': True,
        'eu_authorized': False,
        'uk_authorized': False,
        'export_control_verified': False,  # External users not verified
        'purpose': 'Customer portal training - order tracking, self-service',
        'company_name': 'Midwest Fleet Services',
    },
]

# Outside contacts at a supplier: no login and no group, only the person to come to.
# The late-deliveries card names the deliveries contact as who to chase; a SCAR goes
# to the quality contact.
SUPPLIER_CONTACTS = [
    {'email': 'dana.fischer@greatlakesdiesel.com', 'first_name': 'Dana', 'last_name': 'Fischer',
     'company_name': 'Great Lakes Diesel', 'contact_role': 'EXPEDITING'},
    {'email': 'rob.lindqvist@greatlakesdiesel.com', 'first_name': 'Rob', 'last_name': 'Lindqvist',
     'company_name': 'Great Lakes Diesel', 'contact_role': 'QUALITY'},
]


class DemoUserSeeder(BaseSeeder):
    """
    Creates preset demo users with known credentials.

    All users get password 'demo123' and are assigned to appropriate
    TenantGroups based on their role.
    """

    def __init__(self, stdout, style, tenant, scale='small'):
        super().__init__(stdout, style, scale=scale)
        self.tenant = tenant

    def seed(self, companies=None):
        """
        Create all demo users and assign them to tenant groups.

        Args:
            companies: Optional dict of companies by name for linking customer users

        Returns:
            dict with created users organized by role
        """
        self.log("Creating demo users...")

        result = {
            'admin': None,
            'employees': [],
            'customers': [],
            'managers': [],
            'qa_staff': [],
            # The people who run steps on the floor — seeded history is assigned to
            # them, not to the admin, the planner or the document controller.
            'operators': [],
            'by_email': {},
        }

        for user_data in DEMO_USERS:
            user = self._create_user(user_data, companies)
            result['by_email'][user.email] = user

            roles = set(user_data.get('roles') or [user_data['role']])
            if 'Tenant Admin' in roles:
                result['admin'] = user
                result['employees'].append(user)
                result['managers'].append(user)
            elif 'Customer' in roles:
                result['customers'].append(user)
            else:
                result['employees'].append(user)

                if roles & {'Operator', 'Shift Lead'}:
                    result['operators'].append(user)
                if roles & {'QA Manager', 'QA Inspector'}:
                    result['qa_staff'].append(user)
                if 'QA Manager' in roles:
                    result['qa_manager'] = user
                if 'Production Manager' in roles:
                    result['managers'].append(user)
                if 'Document Controller' in roles:
                    result['doc_controller'] = user

        self.log(f"  Created {len(DEMO_USERS)} demo users")
        self._create_supplier_contacts(companies)
        return result

    def _create_supplier_contacts(self, companies):
        for c in SUPPLIER_CONTACTS:
            company = (companies or {}).get(c['company_name'])
            if company is None:
                self.log(f"  Warning: no company {c['company_name']!r} for {c['email']}", warning=True)
                continue
            user, created = User.objects.update_or_create(
                email=c['email'],
                defaults={
                    'username': c['email'], 'first_name': c['first_name'],
                    'last_name': c['last_name'], 'tenant': self.tenant,
                    'user_type': 'PORTAL', 'is_staff': False, 'is_active': True,
                    'is_superuser': False, 'parent_company': company,
                    'contact_role': c['contact_role'],
                })
            if created:
                user.set_unusable_password()
                user.save(update_fields=['password'])

    def _create_user(self, user_data, companies=None):
        """Create a single demo user with all fields explicitly set."""
        # Resolve parent_company if company_name is provided
        parent_company = None
        if user_data.get('company_name') and companies:
            parent_company = companies.get(user_data['company_name'])

        # Build defaults dict with ALL fields explicitly set
        defaults = {
            'username': user_data['email'],
            'first_name': user_data['first_name'],
            'last_name': user_data['last_name'],
            'tenant': self.tenant,
            'user_type': user_data['user_type'],  # UPPERCASE enum value
            'is_staff': user_data['is_staff'],
            'is_active': user_data['is_active'],
            'is_superuser': user_data['is_superuser'],
            'parent_company': parent_company,
            # Export control fields - explicitly set
            'citizenship': user_data['citizenship'],
            'us_person': user_data['us_person'],
            'eu_authorized': user_data['eu_authorized'],
            'uk_authorized': user_data['uk_authorized'],
            'export_control_verified': user_data['export_control_verified'],
        }

        user, created = User.objects.update_or_create(
            email=user_data['email'],
            defaults=defaults
        )

        # Always set password on create, or update if password changed
        if created:
            user.set_password(user_data['password'])
            user.save(update_fields=['password'])

        # When they joined: years back for the established staff (1–8, stable per
        # person), so a training's new-hire grace period has a real new hire to show
        # against — every persona joining on reseed day made it undemonstrable.
        from datetime import timedelta
        from zlib import crc32
        days = user_data.get('joined_days_ago', 365 + crc32(user_data['email'].encode()) % (7 * 365))
        user.date_joined = timezone.now() - timedelta(days=days)
        user.save(update_fields=['date_joined'])

        # Assign to TenantGroup(s) — support `role` (single) or `roles` (list)
        # for multi-role users (e.g., the persona-picker demo user).
        role_names = user_data.get('roles') or [user_data['role']]
        for role_name in role_names:
            self._assign_to_group(user, role_name)

        action = "Created" if created else "Updated"
        if self.verbose:
            roles_str = ", ".join(role_names)
            self.log(f"    {action}: {user.get_full_name() or user.username} ({user.email}) - {roles_str}")

        return user

    def _assign_to_group(self, user, role_name):
        """Assign user to the appropriate TenantGroup using update_or_create."""
        # Map role names to TenantGroup names (from presets.py)
        role_to_group = {
            'Tenant Admin': 'Tenant Admin',
            'QA Manager': 'QA Manager',
            'QA Inspector': 'QA Inspector',
            'Production Manager': 'Production Manager',
            'Shift Lead': 'Shift Lead',
            'Operator': 'Operator',
            'Document Controller': 'Document Controller',
            'Engineering': 'Engineering',
            'Planner': 'Planner',
            'Purchasing': 'Purchasing',
            'Receiving': 'Receiving',
            'Shipping': 'Shipping',
            'Auditor': 'Auditor',
            'Customer': 'Customer',
        }

        group_name = role_to_group.get(role_name)
        if not group_name:
            self.log(f"    Warning: Unknown role '{role_name}' - skipping group assignment")
            return

        # The built-in group by its preset key (preset_group): a renamed one is still it.
        tenant_group = self.preset_group(group_name)
        if tenant_group is None:
            self.log(f"    Warning: TenantGroup '{group_name}' not found for tenant")
            return

        # Use update_or_create to ensure fields are set correctly
        # Explicitly set all fields - do NOT rely on model defaults
        UserRole.objects.update_or_create(
            user=user,
            group=tenant_group,
            facility=None,  # Part of unique_together constraint
            company=None,   # Part of unique_together constraint
            defaults={
                'granted_by': None,  # System-created
                'granted_at': timezone.now(),  # Explicitly set timestamp
            }
        )

    @property
    def verbose(self):
        """Check if verbose output is enabled."""
        return getattr(self, '_verbose', False)

    @verbose.setter
    def verbose(self, value):
        self._verbose = value
