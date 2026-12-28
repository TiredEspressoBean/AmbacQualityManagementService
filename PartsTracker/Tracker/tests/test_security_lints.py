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

    # (L1) No group found by its NAME: groups are renamable and deletable (user ruling
    # 12/28), so a role is reached by its preset key, a permission, or the account type.
    # Each allowed site says why a name is right there.
    _GROUP_NAME_OK = {
        'models/core.py': "User.has_group / has_any_group: name accessors; callers are the literal rule's",
        'services/core/tenant_membership.py': "active_role_members: approval-template role names, kept in step by rename_group",
        'services/mes/shift_notes.py': "audience names chosen in the editor, resolved when the note is published",
        'services/defaults_service.py': "comment",
    }
    _GROUP_NAME = re.compile(
        r"group__name(__in|__iexact)?\s*=|TenantGroup\.objects\.(get|filter|get_or_create)\([^)]*\bname(__iexact)?\s*=\s*['\"]"
        r"|==\s*['\"](Customer|Customers|Tenant Admin)['\"]|<=\s*\{['\"](Customer|Tenant Admin)"
        r"|['\"](Customer|Customers|Tenant Admin)['\"]\s+(not\s+)?in\s"
        r"|\b\w+\.name\s*:\s*\w+\s+for\s+\w+\s+in\s+TenantGroup\b")  # a lookup keyed on the name

    def test_l1_no_group_found_by_name(self):
        found = []
        for sub in ('services', 'viewsets', 'serializers', 'models', 'filters.py', 'adapters.py',
                    'ai_viewsets.py', 'groups.py', 'management/commands/create_temp_admin.py',
                    'management/commands/setup_tenant.py'):
            for rel, src in _files(sub):
                if any(rel.endswith(k) for k in self._GROUP_NAME_OK):
                    continue
                for i, line in enumerate(src.splitlines(), 1):
                    if self._GROUP_NAME.search(line.split('#', 1)[0]):
                        found.append(f"{rel}:{i}: {line.strip()}")
        self.assertFalse(found, (
            "A group found by its name — use its preset_key, a permission, or user_type "
            "(groups are renamable):\n  " + "\n  ".join(found)))

    # (L2) No home-tenant roster: a tenant's people are its MEMBERS (tenant_user_q /
    # active_member_q), wherever homed. Allowed where the home organisation is the rule.
    _HOME_ROSTER_OK = {
        'services/core/user_reconcile.py': "uninvited list: an invitation is the person's home organisation's",
        'services/core/demo_regenerate.py': "the homed set: a session with no chosen tenant lands at home",
        'services/core/audit_visibility.py': "entries written before the tenant stamp fall back to the actor's home",
    }
    _HOME_ROSTER = re.compile(r"User\.objects\.filter\(\s*tenant\s*=|actor__tenant")

    def test_l2_no_home_tenant_roster(self):
        found = []
        for sub in ('services', 'viewsets', 'serializers', 'filters.py', 'ai_viewsets.py'):
            for rel, src in _files(sub):
                if any(rel.endswith(k) for k in self._HOME_ROSTER_OK):
                    continue
                for i, line in enumerate(src.splitlines(), 1):
                    if self._HOME_ROSTER.search(line.split('#', 1)[0]):
                        found.append(f"{rel}:{i}: {line.strip()}")
        self.assertFalse(found, (
            "A roster by home tenant — a tenant's people are its members (tenant_user_q / "
            "active_member_q):\n  " + "\n  ".join(found)))
