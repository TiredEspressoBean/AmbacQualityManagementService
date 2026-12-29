"""Who may act, read off the code (security hotfix 12/17, batch 57b).

The holes this batch closed each came from one shape written by hand:
(a) a viewset's permission override that drops the tenant checks — UserInvitationViewSet
    returned IsAuthenticated alone, so add/change/delete_userinvitation were never
    checked and any tenant's staff edited every tenant's invitations;
(b) a User / UserInvitation lookup in a viewset with no tenant or membership filter —
    a Tenant Admin got another tenant's invitation link, which sets the password;
(c) request.user.tenant in a viewset — the home tenant where the request tenant is meant;
(d) a Celery task building a stand-in request without user._current_tenant — permissions
    judged in the home tenant.
Each fails here on a new copy; the existing ones are listed with why.
"""
import ast
import os
import re

from django.test import SimpleTestCase

ROOT = os.path.join(os.path.dirname(__file__), '..')
NEED = {'TenantModelPermissions', 'TenantAccessPermission'}

# (a) "path:Class" -> why it doesn't take the default stack (IsAuthenticated +
# TenantAccessPermission + TenantModelPermissions).
_NO_MODEL = "tenant access checked; no model of its own for TenantModelPermissions"
_AUDIT = "pre-existing, no TenantAccessPermission — listed for audit (hotfix 12/17)"
ALLOWED_PERMISSIONS = {
    'viewsets/notifications.py:ExternalContactUnsubscribeView': "public by design: a customer contact's unsubscribe link, no sign-in — the token is the credential",
    'viewsets/attention.py:NeedsYouView': _NO_MODEL,
    'viewsets/core.py:ContentTypeViewSet': _NO_MODEL,
    'viewsets/dashboard.py:DashboardViewSet': _NO_MODEL,
    'viewsets/dms.py:ChatSessionViewSet': _NO_MODEL,
    'viewsets/master_workbook.py:MasterWorkbookViewSet': _NO_MODEL,
    'viewsets/notifications.py:PersonalRuleViewSet': "the user's own rules; " + _NO_MODEL,
    'viewsets/notifications.py:PersonalScheduleViewSet': "the user's own schedules; " + _NO_MODEL,
    'viewsets/notifications.py:NotificationFeedViewSet': "the user's own feed; " + _NO_MODEL,
    'viewsets/receipts.py:ReceiptsViewSet': _NO_MODEL,
    'viewsets/scan.py:ScanViewSet': _NO_MODEL,
    'viewsets/spc.py:SPCViewSet': _NO_MODEL,
    'viewsets/tenant.py:TenantGroupViewSet': _NO_MODEL,
    'viewsets/tenant.py:TenantLLMProviderViewSet': _NO_MODEL,
    'viewsets/base.py:NonTenantModelViewSet': "models with no tenant (platform data)",
    'viewsets/tenant.py:SignupView': "public: creates a tenant",
    'viewsets/tenant.py:CurrentTenantView': "AllowAnyWithTenantAccess: the request's tenant",
    'viewsets/tenant.py:TenantViewSet': "IsAdminUser: platform staff only",
    'viewsets/notifications.py:NotificationEventTypeCatalogView': "a static catalog",
    'viewsets/notifications.py:ScheduledContentProviderCatalogView': "a static catalog",
    'viewsets/core.py:ScopeView': _AUDIT,
    'viewsets/tenant.py:TenantSettingsView': _AUDIT,
    'viewsets/tenant.py:TenantLogoView': _AUDIT,
    'viewsets/tenant.py:PermissionListView': _AUDIT,
    'viewsets/tenant.py:PresetListView': _AUDIT,
    'viewsets/tenant.py:EffectivePermissionsView': "another user's only within the request tenant (is_tenant_user)",
    'viewsets/tenant.py:UserTenantsView': "the user's own tenants",
    'viewsets/tenant.py:DemoResetView': _AUDIT,
    'viewsets/tenant.py:SwitchTenantView': "the user's own tenants (membership checked)",
}

# (b) "path:line-free key" -> why a User / UserInvitation lookup needs no tenant filter.
# Keyed by the call's source, so a moved line doesn't break it but a new lookup does.
ALLOWED_USER_LOOKUPS = {
    "User.objects.filter(parent_company=user.parent_company)":
        "a portal user's own company's people (UserViewSet.get_queryset's count)",
    "User.objects.filter(email=email)":
        "invite_viewer: an existing account by email, joined to this tenant's order",
    "User.objects.filter(email=value)": "signup: email is unique across the platform",
}
_MARK = 'user-lookup-ok'


def _files(sub):
    base = os.path.join(ROOT, sub)
    if base.endswith('.py'):
        yield os.path.relpath(base, ROOT).replace(os.sep, '/'), open(base, encoding='utf-8').read()
        return
    for dirpath, _, files in os.walk(base):
        for fn in sorted(files):
            if fn.endswith('.py'):
                path = os.path.join(dirpath, fn)
                yield os.path.relpath(path, ROOT).replace(os.sep, '/'), open(path, encoding='utf-8').read()


def _names(node):
    return {n.id if isinstance(n, ast.Name) else n.attr
            for n in ast.walk(node) if isinstance(n, (ast.Name, ast.Attribute))}


def _is_view(cls) -> bool:
    bases = ' '.join(ast.unparse(b) for b in cls.bases)
    return not cls.name.endswith('Serializer') and any(
        w in bases for w in ('ViewSet', 'APIView', 'View', 'Mixin'))


class SecurityLintTests(SimpleTestCase):

    def test_a_permission_overrides_keep_the_tenant_checks(self):
        found = []
        for rel, src in _files('viewsets'):
            for cls in (n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ClassDef)):
                if not _is_view(cls):
                    continue
                key = f"{rel}:{cls.name}"
                for item in cls.body:
                    drops = False
                    if isinstance(item, ast.Assign) and any(
                            getattr(t, 'id', '') == 'permission_classes' for t in item.targets):
                        drops = not NEED <= _names(item.value)
                    elif isinstance(item, ast.FunctionDef) and item.name == 'get_permissions':
                        drops = ('super().get_permissions()' not in ast.unparse(item)
                                 and not NEED <= _names(item))
                    if drops and key not in ALLOWED_PERMISSIONS:
                        found.append(f"{key} ({item.lineno})")
        self.assertFalse(found, (
            "A view's permissions without TenantAccessPermission + TenantModelPermissions "
            "(return super().get_permissions() for the default stack), or list it in "
            "ALLOWED_PERMISSIONS with why:\n  " + "\n  ".join(found)))

    def test_b_user_lookups_in_viewsets_are_tenant_bound(self):
        found = []
        for rel, src in _files('viewsets'):
            lines = src.splitlines()
            for n in ast.walk(ast.parse(src)):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr in ('get', 'filter')):
                    continue
                v = n.func.value
                if not (isinstance(v, ast.Attribute) and v.attr == 'objects'
                        and isinstance(v.value, ast.Name) and v.value.id in ('User', 'UserInvitation')):
                    continue
                if any(k.arg and ('tenant' in k.arg or 'member' in k.arg) for k in n.keywords):
                    continue
                # Membership through the one rule: `filter(tenant_user_q(tenant), …)`.
                if any(isinstance(a, ast.Call) and getattr(a.func, 'id', getattr(a.func, 'attr', ''))
                       in ('tenant_user_q', 'active_member_q') for a in n.args):
                    continue
                # The mark on the call's lines or the two above it.
                if any(_MARK in lines[i] for i in range(max(0, n.lineno - 3), n.end_lineno)):
                    continue
                text = ast.unparse(n)
                if text in ALLOWED_USER_LOOKUPS:
                    continue
                if 'tenant-safe' in lines[n.lineno - 1]:
                    continue
                found.append(f"{rel}:{n.lineno}: {text[:100]}")
        self.assertFalse(found, (
            "A User / UserInvitation lookup in a viewset with no tenant or membership "
            "filter — go through the viewset's scoped queryset (or tenant_user_q), or mark "
            f"it `{_MARK}: <why>`:\n  " + "\n  ".join(found)))

    def test_c_no_home_tenant_in_viewsets(self):
        # Spelled directly, through getattr, or as a fallback off a `user` local.
        home = re.compile(r"request\.user\.tenant\b|getattr\(\s*(self\.)?request\.user,\s*['\"]tenant['\"]"
                          r"|\bor\s+user\.tenant\b")
        found = [f"{rel}:{i}: {line.strip()}"
                 for rel, src in _files('viewsets')
                 for i, line in enumerate(src.splitlines(), 1)
                 if home.search(line.split('#', 1)[0])]
        self.assertFalse(found, (
            "request.user.tenant is the user's HOME tenant — use self.tenant / "
            "request.tenant (the tenant the request is for):\n  " + "\n  ".join(found)))

    def test_e_plain_model_lookups_by_a_request_id_go_through_a_scoped_parent(self):
        """(b)'s shape on every model with no tenant column (ProcessStep, StepEdge, …):
        `.objects.filter/get` keyed by a value read off the request reads any tenant's
        rows. Resolve the parent through its tenant-scoped queryset first and key on
        that, or mark the line `tenant-safe: <why>`."""
        from django.apps import apps
        plain = {m.__name__ for m in apps.get_app_config('Tracker').get_models()
                 if not any(f.name == 'tenant' for f in m._meta.local_fields)}
        plain -= {'User', 'UserInvitation', 'Tenant'}   # (b) above, and the tenant itself

        def from_request(node):
            return any(isinstance(a, ast.Attribute) and a.attr in ('query_params', 'data', 'kwargs')
                       and 'request' in ast.unparse(a.value) for a in ast.walk(node))

        found = []
        for rel, src in _files('viewsets'):
            lines = src.splitlines()
            for fn in (n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef)):
                tainted = {t.id for n in ast.walk(fn) if isinstance(n, ast.Assign) and from_request(n.value)
                           for t in n.targets if isinstance(t, ast.Name)}
                for n in ast.walk(fn):
                    if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                            and n.func.attr in ('get', 'filter')):
                        continue
                    v = n.func.value
                    if not (isinstance(v, ast.Attribute) and v.attr == 'objects'
                            and isinstance(v.value, ast.Name) and v.value.id in plain):
                        continue
                    if not any(from_request(k.value) or (_names(k.value) & tainted) for k in n.keywords):
                        continue
                    if any('tenant-safe' in lines[i] for i in range(max(0, n.lineno - 2), n.end_lineno)):
                        continue
                    found.append(f"{rel}:{n.lineno}: {ast.unparse(n)[:100]}")
        self.assertFalse(found, (
            "A model with no tenant column looked up by a value from the request — resolve "
            "its parent through the tenant-scoped queryset first, or mark it "
            "`tenant-safe: <why>`:\n  " + "\n  ".join(found)))

    def test_d_task_stand_in_requests_set_the_tenant(self):
        found = []
        for rel, src in _files('tasks.py'):
            for fn in (n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef)):
                body = ast.unparse(fn)
                if 'SimpleNamespace(user=' in body and '_current_tenant' not in body:
                    found.append(f"{rel}:{fn.name}")
        self.assertFalse(found, (
            "A task's stand-in request without user._current_tenant = tenant — "
            "has_tenant_perm then judges the user's home tenant:\n  " + "\n  ".join(found)))

    # Where L1 and L2 look: every module that runs in the product, the seeders and
    # integrations included.
    _SCAN = ('services', 'viewsets', 'serializers', 'models', 'filters.py', 'adapters.py',
             'ai_viewsets.py', 'api_views.py', 'groups.py', 'tasks.py', 'signals.py',
             'management', '../integrations')

    def _scan(self, check, allowed):
        """Run `check(tree)` -> [(lineno, what)] over every scanned module (tests and
        migrations aside); a finding is allowed when `allowed` has a (path suffix, text
        on that line) key for it."""
        found = []
        for sub in self._SCAN:
            if not os.path.exists(os.path.join(ROOT, sub)):
                continue
            for rel, src in _files(sub):
                if '/tests/' in f'/{rel}' or '/migrations/' in f'/{rel}':
                    continue
                lines = src.splitlines()
                for lineno, what in check(ast.parse(src)):
                    line = lines[lineno - 1]
                    if any((rel.endswith(path) or (path.endswith('/') and rel.startswith(path)))
                           and text in line for path, text in allowed):
                        continue
                    found.append(f"{rel}:{lineno}: {what}: {line.strip()}")
        return found

    # (L1) No group found by its NAME: groups are renamable and deletable (user ruling
    # 12/28), so a role is reached by its preset key, a permission, or the account type.
    # Read off the syntax tree, so a variable, name__in, a multi-line call or a helper
    # given a name is caught as well as a literal. Each allowed site says why a name is
    # right there.
    _GROUP_NAME_OK = {
        ('models/core.py', 'UserRole.objects.filter('): "User.has_group / has_any_group: the name accessors themselves",
        ('models/core.py', 'self.has_group('): "is_internal_staff / is_customer accessors: callers are the literal rule's",
        ('services/core/tenant_membership.py', 'return (active_staff(tenant_id)'):
            "active_role_members: approval-template role names, kept in step by rename_group",
        ('services/core/approval_stages.py', 'auto_assign_by_role'):
            "an approval template's role name, kept in step by rename_group",
        ('services/mes/shift_notes.py', 'UserRole.objects.filter('):
            "audience names chosen in the editor, resolved when the note is published",
        ('services/core/user.py', 'name=group_or_name'): "add_user_to_tenant_group's name form; its callers are linted",
        ('services/core/user.py', 'TenantGroup.objects.get_or_create('):
            "grant_group_to_user: a custom group by the name its caller gives",
        ('services/core/user_reconcile.py', 'name__iexact=name'):
            "the users sheet's Roles column: the group names the admin typed",
        ('viewsets/tenant.py', 'taken = TenantGroup.objects.filter('): "a new group's name must be unused",
        ('groups.py', "name=preset['name']"): "a custom group holding a preset's name keeps it",
        ('management/commands/create_user.py', 'name=group_name'): "the --group name the operator typed",
        ('management/commands/seed/demo/users.py', 'in roles:'):
            "a persona's role list in the seed data (preset names); the group is found by key",
    }
    _GROUP_KW = re.compile(r'^(\w+__)?group__name(__\w+)?$')
    _NAME_KW = re.compile(r'^name(__\w+)?$')
    _NAME_HELPERS = {'has_group', 'has_any_group', 'is_customer', 'has_tenant_group'}
    _QS = {'filter', 'get', 'exclude', 'get_or_create', 'update_or_create'}
    _GROUP_NAME_TEXT = re.compile(
        r"==\s*['\"](Customer|Customers|Tenant Admin)['\"]|<=\s*\{['\"](Customer|Tenant Admin)"
        r"|['\"](Customer|Customers|Tenant Admin)['\"]\s+(not\s+)?in\s"
        r"|\b\w+\.name\s*:\s*\w+\s+for\s+\w+\s+in\s+TenantGroup\b")  # a lookup keyed on the name

    def _group_by_name(self, tree):
        out = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            attr = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, 'id', '')
            kws = [k.arg for k in node.keywords if k.arg]
            if any(self._GROUP_KW.match(k) for k in kws):
                out.append((node.lineno, 'group__name'))
            elif 'TenantGroup' in _names(fn) and attr in self._QS and any(self._NAME_KW.match(k) for k in kws):
                out.append((node.lineno, 'TenantGroup by name'))
            elif attr == 'add_user_to_tenant_group' and len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                out.append((node.lineno, 'group given by name'))
            elif attr in self._NAME_HELPERS:
                out.append((node.lineno, attr))
        return out

    def test_l1_no_group_found_by_name(self):
        found = self._scan(self._group_by_name, self._GROUP_NAME_OK)
        for sub in self._SCAN:
            if not os.path.exists(os.path.join(ROOT, sub)):
                continue
            for rel, src in _files(sub):
                if '/tests/' in f'/{rel}' or '/migrations/' in f'/{rel}':
                    continue
                for i, line in enumerate(src.splitlines(), 1):
                    if self._GROUP_NAME_TEXT.search(line.split('#', 1)[0]) and not any(
                            rel.endswith(path) and text in line for path, text in self._GROUP_NAME_OK):
                        found.append(f"{rel}:{i}: {line.strip()}")
        self.assertFalse(found, (
            "A group found by its name — use its preset_key, a permission, or user_type "
            "(groups are renamable):\n  " + "\n  ".join(found)))

    # (L2) No home-tenant roster: a tenant's people are its MEMBERS (tenant_user_q /
    # active_member_q), wherever homed. Any User query (User / UserModel /
    # get_user_model()) keyed on tenant, tenant_id or tenant__…, in any argument position.
    # Allowed where the home organisation is the rule.
    _HOME_ROSTER_OK = {
        ('services/core/user_reconcile.py', 'User.objects.filter(tenant=tenant'):
            "uninvited list: an invitation is the person's home organisation's",
        ('services/core/demo_regenerate.py', 'homed = '): "the homed set: a session with no chosen tenant lands at home",
        ('services/core/tenant_membership.py', 'exclude(tenant__isnull=True)'):
            "backfill_memberships: a membership row for each account's home tenant",
        ('management/commands/seed/', ''): "seeders read the accounts they created, homed in the seeded tenant",
        ('management/commands/seed_demo.py', ''): "the seed summary counts the accounts it created",
        ('management/commands/seed_demo_training.py', ''): "the training seed's own homed accounts",
        ('management/commands/seed_dev.py', ''): "the dev seed's own homed accounts",
        ('management/commands/populate_test_data.py', ''): "the test-data command's own homed accounts",
    }
    _TENANT_KW = re.compile(r'^tenant(_id|__\w+)?$')

    def _home_roster(self, tree):
        out = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in self._QS):
                continue
            recv = node.func.value
            if not (isinstance(recv, ast.Attribute) and recv.attr in ('objects', 'unscoped', '_default_manager')):
                continue
            base = recv.value
            is_user = (isinstance(base, ast.Name) and base.id in ('User', 'UserModel')) or \
                (isinstance(base, ast.Call) and getattr(base.func, 'id', '') == 'get_user_model')
            if is_user and any(k.arg and self._TENANT_KW.match(k.arg) for k in node.keywords):
                out.append((node.lineno, 'User by tenant'))
        return out

    def test_l2_no_home_tenant_roster(self):
        found = self._scan(self._home_roster, self._HOME_ROSTER_OK)
        found += [f for f in self._scan(
            lambda tree: [(n.lineno, 'actor__tenant') for n in ast.walk(tree) if isinstance(n, ast.Call)
                          and any(k.arg and k.arg.startswith('actor__tenant') for k in n.keywords)],
            {('services/core/audit_visibility.py', ''): "entries before the tenant stamp fall back to the actor's home"})]
        self.assertFalse(found, (
            "A roster by home tenant — a tenant's people are its members (tenant_user_q / "
            "active_member_q):\n  " + "\n  ".join(found)))

    # (T1) A Celery task runs with no tenant context: `SecureModel.objects` there raises
    # TenantContextRequired (queued invitation emails all failed this way, behind a
    # "tenant-safe" comment). Inside a task body, a SecureModel's `.objects` is read only
    # within `with tenant_context(...)`; outside, use `.unscoped` / `.all_tenants` with an
    # explicit tenant filter. A comment doesn't excuse it.
    _TASK_FILES = ('tasks.py', 'services/core/notifications/tasks.py', 'reports/tasks.py',
                   '../integrations/tasks.py')

    def test_t1_task_bodies_read_secure_models_in_a_tenant_context(self):
        from django.apps import apps
        from Tracker.models.core import SecureModel
        secure = {m.__name__ for m in apps.get_models() if issubclass(m, SecureModel)}

        def is_task(fn):
            return any('shared_task' in ast.unparse(d) or '.task' in ast.unparse(d)
                       for d in fn.decorator_list)

        def in_context(node, parents):
            return any(isinstance(p, ast.With) and any('tenant_context' in ast.unparse(i.context_expr)
                                                       for i in p.items) for p in parents)

        found = []
        for sub in self._TASK_FILES:
            if not os.path.exists(os.path.join(ROOT, sub)):
                continue
            for rel, src in _files(sub):
                tree = ast.parse(src)
                for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and is_task(n)]:
                    stack = [(fn, [])]
                    while stack:
                        node, parents = stack.pop()
                        if (isinstance(node, ast.Attribute) and node.attr == 'objects'
                                and isinstance(node.value, ast.Name) and node.value.id in secure
                                and not in_context(node, parents)):
                            found.append(f"{rel}:{node.lineno}: {fn.name}: {node.value.id}.objects")
                        for child in ast.iter_child_nodes(node):
                            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                                continue   # a nested helper runs where it's called
                            stack.append((child, parents + [node]))
        self.assertFalse(found, (
            "A SecureModel's .objects in a Celery task outside tenant_context — a worker has "
            "no tenant; use tenant_context, or .unscoped / .all_tenants with an explicit "
            "tenant filter:\n  " + "\n  ".join(sorted(found))))
