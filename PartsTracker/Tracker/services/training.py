"""
Training Authorization Service

Provides work authorization checks based on training requirements.
Aggregates requirements from Step, Process, and EquipmentType levels.

Authorization is competency-LEVEL aware: each requirement carries a
`min_level` (1-4, see `CompetencyLevel`), and a user is authorized for a
training type when the max level among their in-date records for that type
is >= the strictest required min_level.

Usage:
    from Tracker.services.training import check_training_authorization

    # Check if user can perform a step
    result = check_training_authorization(
        user=operator,
        step=inspection_step,
        process=fuel_injector_process,
        equipment_type=cmm_type  # optional
    )

    if result.authorized:
        # Proceed with work
    else:
        # Block or warn based on result.missing
"""

from dataclasses import dataclass, field
from django.db import models, transaction
from django.utils import timezone
from Tracker.models import TrainingRequirement
from Tracker.services.core.clock import tenant_today
from Tracker.services.core.tenant_membership import active_member_q


def _working_day(user):
    """Today on the clock of the organisation being worked in (the tenant context),
    the person's home one only when there is none — a member homed elsewhere was judged
    on their home plant's day."""
    from Tracker.utils.tenant_context import get_current_tenant_id
    return tenant_today(get_current_tenant_id() or user.tenant_id)


# ---- Versioning ------------------------------------------------------------
#
# TrainingType is versioned: each revision is its own row. Requirements are
# configuration and follow the type to its new version; TrainingRecords are
# history and stay on the version they were earned against. So a qualification
# read can never compare `record.training_type_id == requirement.training_type_id`
# — after one revision that matches nobody. Every read below compares by LINEAGE
# (the root of the version chain) instead.

def create_new_training_type_version(training_type, *, user=None, change_description=None,
                                     **field_updates):
    """Create a new version of a TrainingType and repoint its requirements.

    Deliberately NOT repointed: `TrainingRecord.training_type`. A record is
    evidence that someone completed the curriculum as it stood then; it stays on
    that version. Qualification reads resolve both sides to the chain root
    (`training_type_lineage`), so an existing record still satisfies a
    requirement that now points at the new version.
    """
    from Tracker.models import TrainingType

    with transaction.atomic():
        new = super(TrainingType, training_type).create_new_version(
            user=user, change_description=change_description, **field_updates,
        )
        # tenant-safe: reverse relation of an in-tenant TrainingType row.
        training_type.requirements.all().update(training_type=new.pk)
        _repoint_reminders(training_type, new)
    return new


def _repoint_reminders(old, new) -> None:
    """Training-due reminders that name this training follow it to its new version, as
    its requirements do. The fire would still match the old id through the lineage, but
    the editor lists current versions only: it showed the training un-ticked, and saving
    widened the reminder to every training (walk 2026-11-30)."""
    from Tracker.models import NotificationSchedule
    old_id, new_id = str(old.pk), str(new.pk)
    for sched in NotificationSchedule.objects.filter(  # tenant-safe: explicit tenant filter
            tenant_id=old.tenant_id, provider_kind='training_due',
            provider_params__training_type_ids__contains=[old_id]):
        params = dict(sched.provider_params)
        params['training_type_ids'] = [new_id if t == old_id else t
                                       for t in params['training_type_ids']]
        # A param edit, not a schedule change: update() skips save()'s full_clean.
        NotificationSchedule.objects.filter(pk=sched.pk).update(provider_params=params)  # tenant-safe: pk of a tenant-filtered row


# ---- Writes: requirements and records ---------------------------------------
#
# Every creator and editor of a TrainingRequirement / TrainingRecord goes through
# these (serializers, the requirement spreadsheet importer, step versioning's copy,
# seeds). They used to live in the models' save(): a requirement ran full_clean()
# on every save, and a record filled expires_date from its training type. CLAUDE.md
# keeps save() to self-contained auto-fill, so both moved here unchanged.

def validate_training_requirement(requirement) -> None:
    """Raise django `ValidationError` when the requirement is invalid: not exactly
    one target (`TrainingRequirement.clean`), a duplicate of the same training on
    the same target (the unique constraints), or a bad field value. The same
    `full_clean()` the model's save() used to run, so the same errors. A NEW requirement
    must name the training's current version: requirements follow the type to each new
    version, so one made on an old version would be stranded there."""
    from django.core.exceptions import ValidationError
    if (requirement._state.adding and requirement.training_type_id
            and not requirement.training_type.is_current_version):
        raise ValidationError({'training_type': "That's an old version of the training; "
                                                "require its current version."})
    requirement.full_clean()


def save_training_requirement(requirement):
    """Validate, then save. The one write path for a TrainingRequirement."""
    validate_training_requirement(requirement)
    requirement.save()
    return requirement


@transaction.atomic
def archive_training_type(training_type) -> None:
    """Delete (archive) a training type and the requirements that name it: a deleted
    type kept gating Start Work and the scheduler through its requirements, while the
    Due view and pickers had dropped it. Records stay — they're history. Every version
    of the type goes (its lineage): records stay on the version they were earned
    against, so archiving only the current one left older versions' records reminding."""
    from Tracker.models import TrainingType
    lineage = training_type_lineage(training_type.tenant_id)
    root = lineage.get(training_type.id, training_type.id)
    versions = [tid for tid, r in lineage.items() if r == root] or [training_type.id]
    for requirement in TrainingRequirement.objects.filter(  # tenant-safe: .objects auto-scopes
            training_type_id__in=versions, archived=False):
        requirement.delete()
    for version in TrainingType.objects.filter(pk__in=versions, archived=False):  # tenant-safe: .objects auto-scopes
        version.delete()


def create_training_requirement(**fields):
    """Create a validated TrainingRequirement."""
    from Tracker.models import TrainingRequirement
    return save_training_requirement(TrainingRequirement(**fields))


def update_training_requirement(requirement, **changes):
    """Apply `changes` to a requirement, validate, and save."""
    for name, value in changes.items():
        setattr(requirement, name, value)
    return save_training_requirement(requirement)


def upsert_training_requirement(*, defaults=None, **lookup):
    """`update_or_create` through the validating write path (seeds). Returns
    `(requirement, created)`."""
    from Tracker.models import TrainingRequirement
    # tenant-safe: callers pass `tenant` in the lookup (seeds run outside a request).
    existing = TrainingRequirement.objects.filter(**lookup).first()
    if existing is not None:
        return update_training_requirement(existing, **(defaults or {})), False
    return create_training_requirement(**lookup, **(defaults or {})), True


def get_or_create_training_requirement(*, defaults=None, **lookup):
    """`get_or_create` through the validating write path (seeds): an existing row
    is returned untouched. Returns `(requirement, created)`."""
    from Tracker.models import TrainingRequirement
    # tenant-safe: callers pass `tenant` in the lookup (seeds run outside a request).
    existing = TrainingRequirement.objects.filter(**lookup).first()
    if existing is not None:
        return existing, False
    return create_training_requirement(**lookup, **(defaults or {})), True


def default_training_expiry(training_type, completed_date):
    """The expiry a record gets when none is given: `completed_date` plus the type's
    `validity_period_days`, or None when the type never expires (or no date)."""
    from datetime import timedelta
    if completed_date and training_type is not None and training_type.validity_period_days:
        return completed_date + timedelta(days=training_type.validity_period_days)
    return None


def apply_training_record_defaults(record) -> None:
    """Fill `expires_date` from the training type when it is not set, and remember it
    was calculated (`expiry_derived`) so a later correction recalculates it."""
    if not record.expires_date:
        record.expires_date = default_training_expiry(record.training_type, record.completed_date)
        record.expiry_derived = record.expires_date is not None


# Everything on a record says what the certification is — who, what training, when, who
# trained, the assessed level, how long it holds — so changing any of it is certifying.
# A note isn't.
NON_CERTIFYING_FIELDS = frozenset({'notes'})


def save_training_record(record, certified_by=None, *, certifying=True):
    """Fill defaults, mark self-certification, then save. The one write path for a
    TrainingRecord. `certified_by` is who is recording it (the request user);
    `certifying` is whether this write records the certification (a create, or a change
    to anything but NON_CERTIFYING_FIELDS)."""
    apply_training_record_defaults(record)
    # Self-certified: the trainee is the trainer, or certified their own completion.
    # Allowed any time; always marked, and the mark stays once set (ruling 2026-12-17).
    own = certified_by is not None and getattr(certified_by, 'pk', None) == record.user_id
    record.self_certified = bool(
        record.self_certified
        or (record.trainer_id is not None and record.trainer_id == record.user_id)
        or (certifying and own))
    record.save()
    return record


def create_training_record(certified_by=None, **fields):
    """Create a TrainingRecord, its expiry defaulted from the training type."""
    from Tracker.models import TrainingRecord
    record = TrainingRecord(**fields)
    # An expiry sent equal to the calculated one (the form pre-fills it) is the
    # calculated one — the same reading the migration gave existing records.
    if record.expires_date and record.expires_date == default_training_expiry(
            record.training_type, record.completed_date):
        record.expiry_derived = True
    return save_training_record(record, certified_by=certified_by)


def update_training_record(record, certified_by=None, **changes):
    """Apply `changes` to a record, fill defaults, and save. A change to what the
    certification is — anything but a note — by the trainee marks it self-certified."""
    certifying = any(name not in NON_CERTIFYING_FIELDS and getattr(record, name) != value
                     for name, value in changes.items())
    # The expiry (ruling 12/28): one typed in stays as typed; a calculated one is
    # recalculated when the completion date or training type is corrected; clearing the
    # field recalculates it. The form sends the record back whole, so an expiry equal to
    # the stored one isn't a typed-in change.
    if 'expires_date' in changes and changes['expires_date'] != record.expires_date:
        if changes['expires_date']:
            record.expiry_derived = False
    elif record.expiry_derived and any(
            name in changes and getattr(record, attr) != changes[name]
            for name, attr in (('completed_date', 'completed_date'), ('training_type', 'training_type'))):
        changes = {**changes, 'expires_date': None}
    for name, value in changes.items():
        setattr(record, name, value)
    return save_training_record(record, certified_by=certified_by, certifying=certifying)


def upsert_training_record(*, defaults=None, **lookup):
    """`update_or_create` through the defaulting write path (seeds). Returns
    `(record, created)`."""
    from Tracker.models import TrainingRecord
    # tenant-safe: callers pass `tenant` in the lookup (seeds run outside a request).
    existing = TrainingRecord.objects.filter(**lookup).first()
    if existing is not None:
        return update_training_record(existing, **(defaults or {})), False
    return create_training_record(**lookup, **(defaults or {})), True


def training_type_lineage(tenant_id) -> dict:
    """Map every TrainingType version id in a tenant to its chain root id.

    One query over `(id, previous_version_id)`; archived versions included,
    since a record may point at any version. A type that never versioned maps
    to itself, so for unversioned data this is the identity.
    """
    from Tracker.models import TrainingType

    # tenant-safe: explicit tenant filter; all_tenants so this also works in
    # scheduler/beat code paths that pass a tenant rather than set a context.
    parent = dict(
        TrainingType.all_tenants.filter(tenant_id=tenant_id)
        .values_list('id', 'previous_version_id')
    )
    roots: dict = {}
    for tid in parent:
        seen = {tid}
        cur = tid
        while parent.get(cur) is not None and parent[cur] not in seen:
            cur = parent[cur]
            seen.add(cur)
        roots[tid] = cur
    return roots


def _lineage_ids(lineage: dict, training_type_id) -> set:
    """Every version id in the same chain as `training_type_id`."""
    root = lineage.get(training_type_id, training_type_id)
    ids = {tid for tid, r in lineage.items() if r == root}
    ids.add(training_type_id)
    return ids


def required_level(requirement) -> int:
    """The level a requirement asks for. A completion-only training is done or not done:
    any in-date record satisfies it, whatever level the record carries."""
    if requirement.training_type.completion_only:
        return 1  # CompetencyLevel's lowest: any record at all
    return requirement.min_level


@dataclass
class TrainingAuthorizationResult:
    """Result of a training authorization check."""

    authorized: bool
    """True if user meets every required training at the required level."""

    missing: list = field(default_factory=list)
    """List of (training_type_name, reason) tuples for missing/expired/under-level training."""

    verified: list = field(default_factory=list)
    """List of (training_type_name, expires_date) tuples for satisfied training."""

    def to_dict(self):
        """Convert to JSON-serializable dict for API responses / audit snapshots."""
        return {
            'authorized': self.authorized,
            'missing': [
                {'training': name, 'reason': reason}
                for name, reason in self.missing
            ],
            'verified': [
                {'training': name, 'expires': expires.isoformat() if expires else None}
                for name, expires in self.verified
            ],
        }


def get_required_training(step, process=None, equipment_type=None):
    """
    Get the training required for work, with the minimum level for each.

    Aggregates requirements from:
    - Step-level requirements
    - Process-level requirements (if process provided)
    - EquipmentType-level requirements (if equipment_type provided)

    When the same TrainingType is required by more than one source, the
    STRICTEST (highest) min_level wins.

    Returns:
        Dict mapping TrainingType instance -> required min_level (int)
    """
    required: dict = {}

    def _absorb(requirements):
        for req in requirements:
            tt = req.training_type
            if required_level(req) > required.get(tt, 0):
                required[tt] = required_level(req)

    # A deleted requirement is archived (soft delete), and a related manager doesn't
    # leave those out: Start Work and the scheduler's qualified list kept enforcing
    # requirements the editor showed as removed (hunt 2026-11-05).
    _absorb(step.training_requirements.filter(TrainingRequirement.in_force()).select_related('training_type'))
    if process:
        _absorb(process.training_requirements.filter(TrainingRequirement.in_force()).select_related('training_type'))
    if equipment_type:
        _absorb(equipment_type.training_requirements.filter(TrainingRequirement.in_force()).select_related('training_type'))

    return required


def get_user_current_levels(user, lineage=None):
    """
    Get the user's current (in-date) competency level for each training type.

    A user may hold several records for one training type over time
    (renewals / progression); the current competency is the MAX level among
    their in-date records. Records against different VERSIONS of one training
    type count as the same training — they fold together under the chain root.

    Args:
        lineage: optional `training_type_lineage(...)` map, to reuse one the
            caller already built.

    Returns:
        Dict mapping training-type LINEAGE root id -> (level, expires_date).
        For a type that never versioned, the root id is its own id.
    """
    from Tracker.models import TrainingRecord

    today = _working_day(user)

    # tenant-safe: scoped to a specific user; users belong to one tenant
    current_records = TrainingRecord.objects.filter(archived=False,
        user=user
    ).filter(
        models.Q(expires_date__isnull=True) | models.Q(expires_date__gte=today)
    ).select_related('training_type')

    if lineage is None:
        lineage = training_type_lineage(user.tenant_id)

    levels: dict = {}
    for record in current_records:
        key = lineage.get(record.training_type_id, record.training_type_id)
        existing = levels.get(key)
        if existing is None or record.level > existing[0]:
            levels[key] = (record.level, record.expires_date)

    return levels


def check_training_authorization(
    user,
    step,
    process=None,
    equipment_type=None
) -> TrainingAuthorizationResult:
    """
    Check if a user is authorized to perform work based on training requirements.

    Args:
        user: The operator/user
        step: The Step being performed
        process: The Process context (optional, for process-level requirements)
        equipment_type: The EquipmentType being used (optional)

    Returns:
        TrainingAuthorizationResult with authorization status and details
    """
    required = get_required_training(step, process, equipment_type)

    # No requirements = authorized
    if not required:
        return TrainingAuthorizationResult(authorized=True)

    lineage = training_type_lineage(next(iter(required)).tenant_id)
    user_levels = get_user_current_levels(user, lineage=lineage)

    missing = []
    verified = []

    for training_type, min_level in required.items():
        held = user_levels.get(lineage.get(training_type.id, training_type.id))

        if held is not None and held[0] >= min_level:
            verified.append((training_type.name, held[1]))
        elif held is not None:
            # Holds a current record but below the required level.
            missing.append((
                training_type.name,
                f"Level {held[0]}, needs Level {min_level}",
            ))
        else:
            # No current record — expired or never completed.
            from Tracker.models import TrainingRecord
            expired_record = TrainingRecord.objects.filter(archived=False,
                user=user,
                training_type_id__in=_lineage_ids(lineage, training_type.id),  # tenant-safe: ids from the tenant-filtered lineage
                expires_date__lt=_working_day(user)
            ).order_by('-expires_date').first()

            if expired_record:
                reason = f"Expired {expired_record.expires_date}"
            else:
                reason = f"Not completed (needs Level {min_level})"

            missing.append((training_type.name, reason))

    return TrainingAuthorizationResult(
        authorized=len(missing) == 0,
        missing=missing,
        verified=verified
    )


def get_training_snapshot(user, step, process=None, equipment_type=None) -> dict:
    """
    Create a snapshot of training status for audit trail.

    Use this when recording work completion to preserve the training
    state at the time of execution.

    Returns:
        Dict suitable for storing in JSONField
    """
    result = check_training_authorization(user, step, process, equipment_type)
    return result.to_dict()


def get_qualified_users_for_step(step, process=None, equipment_type=None, tenant=None):
    """
    Get all users who are qualified to perform a step.

    A user is qualified only if, for EVERY required training type, they hold a
    current (in-date) record at or above that requirement's min_level.

    Args:
        step: The Step
        process: Optional Process context
        equipment_type: Optional EquipmentType
        tenant: Optional Tenant to filter users

    Returns:
        QuerySet of User objects who meet every requirement at the required level
    """
    from Tracker.models import User, TrainingRecord

    required = get_required_training(step, process, equipment_type)

    if not required:
        # No requirements = all users qualified
        qs = User.objects.all()
        if tenant:
            qs = qs.filter(active_member_q(tenant))  # its members, wherever homed
        return qs

    today = tenant_today(tenant or next(iter(required)).tenant_id)

    # Each requirement has its own level threshold, so we can't use a single
    # distinct-count; intersect the qualifying user sets per (type, min_level).
    # A record against ANY version of the required type counts (records stay on
    # the version they were earned against; requirements follow the type).
    # tenant-safe: training types are already tenant-scoped upstream; RLS applies
    lineage = training_type_lineage(next(iter(required)).tenant_id)
    qualified_user_ids = None
    for training_type, min_level in required.items():
        ids = set(
            TrainingRecord.objects.filter(archived=False,
                training_type_id__in=_lineage_ids(lineage, training_type.id),  # tenant-safe: ids from the tenant-filtered lineage
                level__gte=min_level,
            ).filter(
                models.Q(expires_date__isnull=True) | models.Q(expires_date__gte=today)
            ).values_list('user_id', flat=True)
        )
        qualified_user_ids = ids if qualified_user_ids is None else (qualified_user_ids & ids)
        if not qualified_user_ids:
            break

    qs = User.objects.filter(id__in=(qualified_user_ids or set()))
    if tenant:
        qs = qs.filter(active_member_q(tenant))  # its members, wherever homed, not suspended

    return qs


# Coverage bar: an operator counts as "qualified" on a training type at this level+.
QUALIFIED_AT = 3  # CompetencyLevel.QUALIFIED


def get_role_requirements(job_role):
    """
    Get the competence a job role requires, with the minimum level for each.

    Returns:
        Dict mapping TrainingType instance -> required min_level (int).
        Empty dict if job_role is None or has no requirements.
    """
    if job_role is None:
        return {}
    required: dict = {}
    for req in job_role.training_requirements.filter(TrainingRequirement.in_force()).select_related('training_type'):
        tt = req.training_type
        if required_level(req) > required.get(tt, 0):
            required[tt] = required_level(req)
    return required


def build_training_matrix(tenant=None):
    """
    Build the operators x training-types competency matrix.

    Returns a JSON-serializable dict:
        {
          "qualified_at": int,
          "training_types": [{"id", "name"}],
          "operators": [{"id", "name",
                         "cells": [{"training_type", "level", "level_display",
                                    "status", "expires_date"}]}],
          "coverage": [{"training_type", "qualified_count", "expiring_count"}],
        }

    A cell is emitted only when the operator has some standing on that type
    (a current level, or an expired record worth flagging); absent cells mean
    "no training". The current level for a (user, type) is the MAX level among
    the user's in-date records; if none are in-date but an expired record
    exists, the cell shows level 0 with status EXPIRED.
    """
    from Tracker.models import User, TrainingType, TrainingRecord

    # Tenant scoping is critical here: `User` is AbstractUser and its manager is
    # NOT tenant-scoped (unlike SecureModel .objects), so users MUST be filtered
    # by tenant explicitly. Fall back to the active-request tenant (ContextVar)
    # when a tenant isn't passed, and refuse to return anyone with no tenant
    # context rather than leak every tenant's users.
    if tenant is None:
        from Tracker.utils.tenant_context import current_tenant_var
        tenant = current_tenant_var.get()

    # One column per training type — its CURRENT version. Records and role
    # requirements on any version of the chain fold into that column.
    types = list(TrainingType.objects.active_current().order_by('name'))  # tenant-safe: .objects auto-scopes to the request tenant
    tenant_id = getattr(tenant, 'pk', tenant)
    lineage = training_type_lineage(tenant_id) if tenant_id else {}
    column_for_root = {lineage.get(t.id, t.id): t.id for t in types}

    def _column(type_id):
        return column_for_root.get(lineage.get(type_id, type_id), type_id)

    # People with competence at stake: the shop floor (an untrained operator is the
    # gap the matrix exists to show), plus anyone holding a training record or in a role
    # that requires training. Every INTERNAL user made the auditor, the buyer and the
    # dock rows of a matrix about who may do the work (Shift Lead walk).
    # Of the tenant's working staff (active_staff: its members, not only by home tenant).
    from django.db.models import Q
    from Tracker.services.core.tenant_membership import active_staff
    if tenant:
        users_qs = (active_staff(tenant)
                    # The floor roles by their preset keys (groups are renamable).
                    .filter(Q(user_roles__group__preset_key__in=('operator', 'shift_lead', 'qa_inspector'),
                              user_roles__group__tenant=tenant)
                            | Q(training_records__archived=False, training_records__tenant=tenant)
                            | Q(TrainingRequirement.in_force("job_role__training_requirements__")))
                    .distinct())
    else:
        users_qs = User.objects.none()  # no tenant context → don't leak cross-tenant users
    users = list(users_qs.order_by('first_name', 'last_name', 'username'))

    # One pass over the records made in this tenant (the record's own tenant — a member
    # whose home is another tenant holds them here too).
    rec_qs = TrainingRecord.objects.filter(archived=False).select_related('training_type')
    if tenant:
        rec_qs = rec_qs.filter(tenant=tenant)

    # (user_id, type_id) -> best in-date cell dict; plus a set of pairs with an expired record.
    best: dict = {}
    expired_pairs: set = set()
    for rec in rec_qs:
        key = (rec.user_id, _column(rec.training_type_id))
        if rec.is_current:
            cur = best.get(key)
            if cur is None or rec.level > cur['level']:
                best[key] = {
                    'level': rec.level,
                    'expires_date': rec.expires_date,
                    'status': rec.status,
                }
        else:
            expired_pairs.add(key)

    def _display(level):
        from Tracker.models import CompetencyLevel
        return CompetencyLevel(level).label if level else 'None'

    # What each person must hold: their role's requirements plus the all-staff ones.
    from Tracker.models import JobRole
    role_reqs, staff_reqs, _since = _person_requirements(tenant, _column) if tenant else ({}, {}, {})
    completion_only = {t.id for t in types if t.completion_only}
    if staff_reqs and tenant:
        # An all-staff requirement puts every active staff user in the matrix (suspended
        # people and outside contacts aren't staff).
        from Tracker.services.core.tenant_membership import active_staff
        users = list(active_staff(tenant).order_by('first_name', 'last_name', 'username'))

    roles_qs = JobRole.objects.filter(archived=False)
    if tenant:
        roles_qs = roles_qs.filter(tenant=tenant)
    all_roles = {r.id: r for r in roles_qs}
    job_roles = [
        {'id': str(r.id), 'name': r.name}
        for r in sorted((r for r in all_roles.values() if r.active), key=lambda r: r.name)
    ]

    operators = []
    # coverage counters keyed by type_id
    qualified_count = {t.id: 0 for t in types}
    expiring_count = {t.id: 0 for t in types}

    for user in users:
        req = _merge_strictest(role_reqs.get(user.job_role_id, {}), staff_reqs)  # {type_id: level}
        role = all_roles.get(user.job_role_id)
        cells = []
        gap_count = 0

        for t in types:
            key = (user.id, t.id)
            standing = best.get(key)
            required_level = req.get(t.id, 0)

            if standing is not None:
                level = standing['level']
                status = standing['status']
                expires = standing['expires_date']
                if level >= (1 if t.id in completion_only else QUALIFIED_AT):
                    qualified_count[t.id] += 1
                if status == 'EXPIRING_SOON':
                    expiring_count[t.id] += 1
            elif key in expired_pairs:
                level, status, expires = 0, 'EXPIRED', None
            else:
                level, status, expires = 0, 'NONE', None

            gap = required_level > 0 and level < required_level
            if gap:
                gap_count += 1

            # Emit a cell when the operator has standing OR the role requires it
            # (so an unmet requirement shows as a gap even with no training).
            if standing is not None or key in expired_pairs or required_level > 0:
                cells.append({
                    'training_type': str(t.id),
                    'level': level,
                    'level_display': (('Completed' if level else 'None') if t.id in completion_only
                                      else _display(level)),
                    'status': status,
                    'expires_date': expires,
                    'required_level': required_level,
                    'gap': gap,
                })

        operators.append({
            'id': user.id,
            'name': user.get_full_name() or user.username,
            'job_role': str(user.job_role_id) if user.job_role_id else None,
            'job_role_name': role.name if role else '',
            'required_count': len(req),
            'gap_count': gap_count,
            'cells': cells,
        })

    return {
        'qualified_at': QUALIFIED_AT,
        'job_roles': job_roles,
        'training_types': [{'id': str(t.id), 'name': t.name} for t in types],
        'operators': operators,
        'coverage': [
            {
                'training_type': str(t.id),
                'qualified_count': qualified_count[t.id],
                'expiring_count': expiring_count[t.id],
            }
            for t in types
        ],
    }


# ---- What each person must hold, and what is due ---------------------------

def _person_requirements(tenant, column) -> tuple[dict, dict, dict]:
    """The requirements that fall on PEOPLE (not on a step or process): per job role,
    and on all staff. Returns ``({job_role_id: {column: level}}, {column: level}, since)``:
    the strictest level per column, completion-only types needing any record; and
    ``since[(job_role_id or None, column)]``, when that requirement was first made — a
    new requirement's grace runs from then, not from a long-standing person's joining."""
    from Tracker.models import TrainingRequirement
    role_reqs: dict = {}
    staff_reqs: dict = {}
    since: dict = {}
    qs = (TrainingRequirement.objects  # tenant-safe: explicit tenant filter below
          .filter(tenant=tenant)
          .filter(TrainingRequirement.in_force())
          .filter(models.Q(job_role__isnull=False) | models.Q(all_staff=True))
          .select_related('training_type'))
    for req in qs:
        d = staff_reqs if req.all_staff else role_reqs.setdefault(req.job_role_id, {})
        col = column(req.training_type_id)
        if required_level(req) > d.get(col, 0):
            d[col] = required_level(req)
        key = (None if req.all_staff else req.job_role_id, col)
        if key not in since or req.created_at < since[key]:
            since[key] = req.created_at
    return role_reqs, staff_reqs, since


def _merge_strictest(a: dict, b: dict) -> dict:
    merged = dict(a)
    for k, v in b.items():
        if v > merged.get(k, 0):
            merged[k] = v
    return merged


DUE_MISSING = 'MISSING'
DUE_OVERDUE = 'OVERDUE'
DUE_EXPIRING = 'EXPIRING'
# Holds the training in date, below the level the work needs (walk 2026-12-02: it read
# "Missing" for someone current at L1 where L3 is required).
DUE_BELOW_LEVEL = 'BELOW_LEVEL'


@dataclass(frozen=True)
class TrainingDue:
    """One person's one training that needs doing."""
    user_id: int
    user_name: str
    training_type_id: str
    training_name: str
    status: str            # DUE_MISSING | DUE_BELOW_LEVEL | DUE_OVERDUE | DUE_EXPIRING
    days: int | None       # overdue / missing-past-grace by N days, or expires in N days
    due_date: object       # date | None: expiry, or joined + grace; None = due from day one
    held_level: int | None = None       # BELOW_LEVEL: the in-date level they hold
    required_level: int | None = None   # BELOW_LEVEL: the level the work needs

    @property
    def status_text(self) -> str:
        if self.status == DUE_EXPIRING:
            return f"Expires in {self.days} day{'' if self.days == 1 else 's'}"
        if self.status == DUE_OVERDUE:
            return f"Overdue {self.days} day{'' if self.days == 1 else 's'}"
        if self.status == DUE_BELOW_LEVEL:
            return f"Below required level (L{self.held_level} of L{self.required_level})"
        return "Missing"


def training_due(tenant, *, training_type_ids=None, include_missing=True,
                 include_overdue=True, expiring_within_days=None, user=None) -> list[TrainingDue]:
    """Everyone's — or one ``user``'s — training that is missing, overdue or expiring,
    against the requirements that fall on people: their job role's, and all staff's.

    The one calculation behind the "Due" view and the training-due reminder schedule.
    - MISSING: no in-date record at the required level and none at it that lapsed,
      counted only once the type's ``complete_within_days`` have passed since it fell on
      the person — whichever is later, their joining or the requirement's making.
    - OVERDUE: every record at the required level has expired (days since the last).
    - EXPIRING: satisfied, but expires within ``expiring_within_days`` (None = off).
    ``training_type_ids`` (any version's id) narrows to those trainings.
    """
    from datetime import timedelta
    from Tracker.models import TrainingRecord, TrainingType
    from Tracker.services.core.clock import plant_tz
    from Tracker.services.core.tenant_membership import active_staff

    tenant_id = getattr(tenant, 'pk', tenant)
    today = tenant_today(tenant_id)
    tz = plant_tz(tenant_id)
    types = {t.id: t for t in TrainingType.objects.active_current().filter(  # tenant-safe: explicit tenant filter
        tenant_id=tenant_id)}
    lineage = training_type_lineage(tenant_id)
    column_for_root = {lineage.get(tid, tid): tid for tid in types}

    def column(type_id):
        return column_for_root.get(lineage.get(type_id, type_id), type_id)

    role_reqs, staff_reqs, since = _person_requirements(tenant_id, column)
    wanted = {column(t) for t in training_type_ids} if training_type_ids else None

    # Working staff only: a suspended person or an outside contact isn't nagged.
    users_qs = active_staff(tenant_id)
    if user is not None:
        users_qs = users_qs.filter(pk=user.pk)
    if not staff_reqs:
        users_qs = users_qs.filter(job_role_id__in=list(role_reqs))
    users = list(users_qs.order_by('first_name', 'last_name', 'username'))
    if not users:
        return []

    records: dict = {}
    # Records made in this tenant (their own tenant), not by the person's home tenant.
    for rec in (TrainingRecord.objects  # tenant-safe: explicit tenant filter
                .filter(tenant_id=tenant_id, archived=False, user__in=users)):
        records.setdefault((rec.user_id, column(rec.training_type_id)), []).append(rec)

    def lasts(rec):  # sort key: no expiry outlasts every date
        return (rec.expires_date is None, rec.expires_date or today)

    items: list[TrainingDue] = []
    for u in users:
        required = _merge_strictest(role_reqs.get(u.job_role_id, {}), staff_reqs)
        for col, level in required.items():
            t = types.get(col)
            if t is None or (wanted is not None and col not in wanted):
                continue
            name = u.get_full_name() or u.username

            def item(status, days, due_date, held_level=None):
                return TrainingDue(user_id=u.id, user_name=name, training_type_id=str(t.id),
                                   training_name=t.name, status=status, days=days,
                                   due_date=due_date, held_level=held_level,
                                   required_level=level if held_level is not None else None)

            # The longest-lasting record AT the required level decides (as the scheduler's
            # lapse check does): a lower-level renewal neither satisfies nor hides it.
            at_level = [r for r in records.get((u.id, col), ()) if r.level >= level]
            held = max(at_level, key=lasts) if at_level else None
            if held is not None and (held.expires_date is None or held.expires_date >= today):
                if (expiring_within_days is not None and held.expires_date is not None
                        and held.expires_date <= today + timedelta(days=expiring_within_days)):
                    items.append(item(DUE_EXPIRING, (held.expires_date - today).days,
                                      held.expires_date))
                continue
            if held is not None:
                if include_overdue:
                    items.append(item(DUE_OVERDUE, (today - held.expires_date).days,
                                      held.expires_date))
                continue
            if not include_missing:
                continue
            # Due from when it fell on them — their joining, or when the requirement was
            # made if that's later (the earliest of their role's and all staff's) — plus
            # any days to complete, on the plant's calendar. With no completion window it
            # was due that day, so it reads overdue from the next (review 2026-12-01).
            made = [since[k] for k in ((u.job_role_id, col), (None, col))
                    if k in since and col in (staff_reqs if k[0] is None
                                              else role_reqs.get(u.job_role_id, {}))]
            fell = max(u.date_joined, min(made)) if made else u.date_joined
            due = fell.astimezone(tz).date() + timedelta(days=t.complete_within_days or 0)
            if today < due:
                continue  # still inside the grace period
            # Held in date, but below the level: not missing — the level is.
            in_date = [r.level for r in records.get((u.id, col), ())
                       if r.expires_date is None or r.expires_date >= today]
            if in_date:
                items.append(item(DUE_BELOW_LEVEL, (today - due).days, due, held_level=max(in_date)))
            else:
                items.append(item(DUE_MISSING, (today - due).days, due))
    return items


# ---- Expiry reminders (beat-task helpers) ----------------------------------

_EXPIRY_REMINDER_DAYS = (30, 60)   # reminder marks (days out), tightest first
_EXPIRED_LOOKBACK_DAYS = 7          # emit `training.expired` once for freshly-lapsed certs


# Records of a training type still in use. A deleted type's records stay as history but
# remind nobody and leave the Expiring / Expired lists (ruling 12/29) — the same notion
# of a live type as TrainingRequirement.in_force.
LIVE_TYPE = models.Q(training_type__archived=False)


def renewed_record_ids(records) -> set:
    """The ids of `records` (with an expiry) a renewal has superseded: another live record
    of the same person and training (the type's lineage — any version) at the SAME OR
    HIGHER level, expiring later or never. A lower-level renewal neither satisfies nor
    hides it (ruling 12/28, as training_due reads it) — except for a completion-only
    training, which is done or not done: any newer completion renews it, whatever level
    is stored (ruling 12/29, as required_level reads it). The one rule the reminders, the
    Expiring list and the printed training record read."""
    from collections import defaultdict
    from Tracker.models import TrainingRecord
    records = [r for r in records if r.expires_date is not None]
    if not records:
        return set()
    lineages = {str(t): training_type_lineage(t) for t in {r.tenant_id for r in records}}

    def root(tenant_id, tt_id):
        return lineages[str(tenant_id)].get(tt_id, tt_id)

    held = defaultdict(list)   # (user, lineage root) -> [(id, level, expires)]
    for rid, user_id, tt_id, level, expires, tenant_id in (
            TrainingRecord.unscoped.filter(  # tenant-safe: records of these records' people
                archived=False, user_id__in={r.user_id for r in records},
                tenant_id__in=set(lineages))
            .values_list('id', 'user_id', 'training_type_id', 'level', 'expires_date', 'tenant_id')):
        held[(user_id, root(tenant_id, tt_id))].append((rid, level, expires))
    out = set()
    for r in records:
        needed = 0 if r.training_type.completion_only else (r.level or 0)
        for rid, level, expires in held[(r.user_id, root(r.tenant_id, r.training_type_id))]:
            if rid != r.pk and (level or 0) >= needed and (expires is None or expires > r.expires_date):
                out.add(r.pk)
                break
    return out


def _training_superseded(record) -> bool:
    """`record` has been renewed (renewed_record_ids)."""
    return record.pk in renewed_record_ids([record])


def training_renewed(record) -> bool:
    """A record with an expiry that a renewal has superseded (renewed_record_ids) —
    whatever its own status: expired, expiring soon, or renewed early. Neither nags about
    it nor counts it as a qualification of its own."""
    return _training_superseded(record)


def notify_expiring_training(record) -> bool:
    """Emit `training.expiring_soon` (at the 60/30-day marks) or `training.expired`
    (freshly lapsed) for a TrainingRecord. Idempotent per (record, window) so daily
    runs don't spam; skips records already superseded by a renewal. Returns True if
    an event was emitted."""
    # A deleted record reminds nobody (the notification audience then leaves out a
    # suspended person).
    if record.expires_date is None or record.archived or record.training_type.archived:
        return False
    if training_renewed(record):
        return False
    days = (record.expires_date - tenant_today(record.tenant)).days
    if days < 0:
        _emit_training_expired(record)
        return True
    window = next((d for d in _EXPIRY_REMINDER_DAYS if days <= d), None)
    if window is None:
        return False
    _emit_training_expiring_soon(record, days_to_expiry=days, window=window)
    return True


def _emit_training_expiring_soon(record, *, days_to_expiry: int, window: int) -> None:
    from Tracker.services.core.notifications import emit
    from Tracker.services.qms.events import TrainingExpiringSoonPayload

    tt = record.training_type
    payload = TrainingExpiringSoonPayload(
        id=str(record.id),
        tenant_id=str(record.tenant_id) if record.tenant_id else "",
        record_id=str(record.id),
        user_id=record.user_id,
        user_name=record.user.get_full_name() or record.user.username,
        training_type_id=str(tt.id),
        training_type_name=tt.name,
        level=record.level,
        level_display=record.get_level_display(),
        expires_date=record.expires_date.isoformat(),
        days_to_expiry=days_to_expiry,
        reminder_window=window,
        # Operator-self routing: the from_payload half of the starter rule's
        # `union` strategy delivers to the subject user alongside the groups.
        recipient_user_ids=[record.user_id] if record.user_id else [],
    )
    emit(
        "training.expiring_soon",
        tenant=record.tenant,
        payload=payload,
        correlation_id=f"training_record:{record.id}",
        # One reminder per window (60, then 30) — keyed by window so it doesn't repeat
        # daily, and by the expiry so a record renewed in place is reminded again
        # (sibling of quality hunt 2026-12-09, Q4).
        idempotency_key=f"training.expiring_soon:{record.id}:{record.expires_date.isoformat()}:{window}",
    )


def _emit_training_expired(record) -> None:
    from Tracker.services.core.notifications import emit
    from Tracker.services.qms.events import TrainingExpiredPayload

    tt = record.training_type
    payload = TrainingExpiredPayload(
        id=str(record.id),
        tenant_id=str(record.tenant_id) if record.tenant_id else "",
        record_id=str(record.id),
        user_id=record.user_id,
        user_name=record.user.get_full_name() or record.user.username,
        training_type_id=str(tt.id),
        training_type_name=tt.name,
        level=record.level,
        level_display=record.get_level_display(),
        expires_date=record.expires_date.isoformat(),
        # Operator-self routing: from_payload half of the starter rule's union.
        recipient_user_ids=[record.user_id] if record.user_id else [],
    )
    emit(
        "training.expired",
        tenant=record.tenant,
        payload=payload,
        correlation_id=f"training_record:{record.id}",
        idempotency_key=f"training.expired:{record.id}:{record.expires_date.isoformat()}",
    )
