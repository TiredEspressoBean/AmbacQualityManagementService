"""
Service for seeding default data (document types, approval templates).

This module provides the canonical definitions for default data and functions
to apply them. Used by both:
- Management commands (setup_document_types, setup_approval_templates)
- Post-migrate signal (apps.py)

Usage:
    from Tracker.services.defaults_service import (
        seed_document_types,
        seed_approval_templates,
        DOCUMENT_TYPES,
        APPROVAL_TEMPLATES,
    )
"""

import logging

from django.db import transaction

from Tracker.models import TenantGroup
from Tracker.services.core.user import preset_groups_named

logger = logging.getLogger(__name__)


# =============================================================================
# DOCUMENT TYPES - Canonical definitions
# =============================================================================

DOCUMENT_TYPES = [
    # SOP, WI, POL and CP carry an annual review so a new facility's review queue
    # fills without anyone setting a period first.
    # Process Documentation
    {"code": "SOP", "name": "Standard Operating Procedure", "requires_approval": True,
     "description": "Company-level procedures defining how processes are performed",
     "default_review_period_days": 365},
    {"code": "WI", "name": "Work Instruction", "requires_approval": True,
     "description": "Step-level instructions for specific manufacturing tasks",
     "default_review_period_days": 365},
    {"code": "POL", "name": "Policy", "requires_approval": True,
     "description": "High-level organizational rules and guidelines",
     "default_review_period_days": 365},
    {"code": "FRM", "name": "Form/Checklist", "requires_approval": True,
     "description": "Blank forms and checklist templates for quality records"},
    {"code": "CP", "name": "Control Plan", "requires_approval": True,
     "description": "Process control plans per IATF 16949 requirements",
     "default_review_period_days": 365},

    # Technical Documentation
    {"code": "DWG", "name": "Drawing/Print", "requires_approval": True,
     "description": "Engineering drawings and prints with GD&T"},
    {"code": "SPEC", "name": "Specification", "requires_approval": True,
     "description": "Technical specifications and requirements documents"},
    {"code": "BOM", "name": "Bill of Materials", "requires_approval": True,
     "description": "Component and assembly lists"},
    {"code": "CAD", "name": "CAD Model", "requires_approval": False,
     "description": "3D/2D CAD source files (STEP, IGES, etc.)"},

    # Material & Supplier Records
    {"code": "MTR", "name": "Material Test Report", "requires_approval": False,
     "description": "Mill certificates and material certifications from suppliers"},
    {"code": "COC", "name": "Certificate of Conformance", "requires_approval": False,
     "description": "Supplier certificates of conformance for incoming materials"},
    {"code": "COA", "name": "Certificate of Analysis", "requires_approval": False,
     "description": "Chemical/material analysis certificates"},
    {"code": "SDS", "name": "Safety Data Sheet", "requires_approval": False,
     "description": "Material safety data sheets (MSDS/SDS)"},
    {"code": "POD", "name": "Proof of Delivery", "requires_approval": False,
     "description": "Shipping and receiving documentation"},

    # Quality Records (Generated)
    {"code": "IR", "name": "Inspection Report", "requires_approval": False,
     "description": "Quality inspection reports generated from inspections"},
    {"code": "TR", "name": "Test Report", "requires_approval": False,
     "description": "Test results and reports"},
    {"code": "NCR", "name": "Nonconformance Report", "requires_approval": False,
     "description": "Nonconformance documentation from dispositions"},

    # Disposition Documentation
    {"code": "CUST_APPR", "name": "Customer Approval Evidence", "requires_approval": False,
     "description": "Customer approval documentation for USE_AS_IS/REPAIR dispositions (emails, POs, faxes)"},
    {"code": "CONT_EVD", "name": "Containment Evidence", "requires_approval": False,
     "description": "Evidence of containment actions taken (photos, segregation tags, etc.)"},
    {"code": "CAR", "name": "Corrective Action Report", "requires_approval": True,
     "description": "Corrective action reports from CAPA system"},
    {"code": "8D", "name": "8D Report", "requires_approval": True,
     "description": "8D problem-solving reports from CAPA system"},
    {"code": "FAI", "name": "First Article Inspection", "requires_approval": True,
     "description": "AS9102 First Article Inspection reports (Forms 1, 2, 3)"},

    # Calibration & Equipment
    {"code": "CAL", "name": "Calibration Certificate", "requires_approval": False,
     "description": "Equipment calibration certificates from cal labs"},
    {"code": "EQM", "name": "Equipment Manual", "requires_approval": False,
     "description": "Equipment manuals and vendor documentation"},

    # Customer & Contract
    {"code": "PO", "name": "Purchase Order", "requires_approval": False,
     "description": "Customer purchase orders"},
    {"code": "CSPEC", "name": "Customer Specification", "requires_approval": False,
     "description": "Customer-specific requirements and specifications"},
    {"code": "NDA", "name": "Non-Disclosure Agreement", "requires_approval": True,
     "description": "Confidentiality and non-disclosure agreements"},
    {"code": "QA", "name": "Quality Agreement", "requires_approval": True,
     "description": "Supplier/customer quality agreements"},

    # Training & Compliance
    {"code": "TRN", "name": "Training Record", "requires_approval": False,
     "description": "Training completion records and certificates"},
    {"code": "CERT", "name": "Certification", "requires_approval": False,
     "description": "Company/facility certifications (ISO, Nadcap, etc.)"},

    # Industry-Specific (Aerospace/Auto)
    {"code": "PPAP", "name": "PPAP Submission", "requires_approval": True,
     "description": "Production Part Approval Process documentation (IATF 16949)"},
    {"code": "PSW", "name": "Part Submission Warrant", "requires_approval": True,
     "description": "PPAP Part Submission Warrant form"},
    {"code": "FMEA", "name": "FMEA", "requires_approval": True,
     "description": "Failure Mode and Effects Analysis documents"},
    {"code": "MSA", "name": "MSA Study", "requires_approval": False,
     "description": "Measurement System Analysis / Gage R&R studies"},
    {"code": "AAR", "name": "Appearance Approval Report", "requires_approval": True,
     "description": "PPAP Element 13 - color, grain, texture approval"},

    # Change Management
    {"code": "ECR", "name": "Engineering Change Request", "requires_approval": True,
     "description": "Request for engineering/design changes"},
    {"code": "ECO", "name": "Engineering Change Order", "requires_approval": True,
     "description": "Approved engineering change orders with effectivity"},

    # Supplier Management
    {"code": "SCAR", "name": "Supplier Corrective Action Request", "requires_approval": True,
     "description": "Corrective action requests issued to suppliers"},

    # General
    {"code": "OTH", "name": "Other", "requires_approval": False,
     "description": "Miscellaneous documents not fitting other categories"},
]


# =============================================================================
# APPROVAL TEMPLATES - Canonical definitions
# =============================================================================

APPROVAL_TEMPLATES = [
    # NOTE: `auto_assign_by_role` and `default_groups_names` are matched against
    # TenantGroup.name EXACTLY — `approval.py` filters
    # `user_roles__group__name=...` and the M2M uses `name__in=[...]`. Group names
    # have NO underscores ("QA Manager", "Document Controller", "Tenant Admin").
    # These carried the old underscored convention, so on every tenant provisioned
    # from this file the lookups matched ZERO rows and the templates auto-assigned
    # to nobody — silently, because a filter that finds nothing is not an error.
    # Measured on the demo tenant before the fix: 3 of 4 templates matched 0 users.
    {
        "template_name": "Document Release Approval",
        "approval_type": "DOCUMENT_RELEASE",
        "auto_assign_by_role": "QA Manager",
        "approval_flow_type": "ALL_REQUIRED",
        "delegation_policy": "OPTIONAL",
        "approval_sequence": "PARALLEL",
        "allow_self_approval": False,
        "default_due_days": 5,
        "escalation_days": 3,
        "default_groups_names": ["QA Manager", "Document Controller"],
    },
    {
        # A Major/Critical CAPA's plan is decided by a QA Manager only (user,
        # 2026-10-20; Production Manager removed 2026-10-28, B3). Not Tenant Admin: an
        # administrator account, not a quality role. A requester who is the only
        # eligible approver may self-approve with a justification
        # (services/core/approval.self_approval_permitted). Critical differs from
        # Major in urgency, not in who decides: shorter due/escalation, no delegating.
        "template_name": "Critical CAPA Approval",
        "approval_type": "CAPA_CRITICAL",
        "auto_assign_by_role": "QA Manager",
        "approval_flow_type": "ANY",
        "delegation_policy": "DISABLED",
        "approval_sequence": "PARALLEL",
        "allow_self_approval": False,
        "default_due_days": 3,
        "escalation_days": 1,
        "default_groups_names": ["QA Manager"],
    },
    {
        "template_name": "Major CAPA Approval",
        "approval_type": "CAPA_MAJOR",
        "auto_assign_by_role": "QA Manager",
        "approval_flow_type": "ANY",
        "delegation_policy": "OPTIONAL",
        "approval_sequence": "PARALLEL",
        "allow_self_approval": False,
        "default_due_days": 5,
        "escalation_days": 2,
        "default_groups_names": ["QA Manager"],
    },
    # No ECO template: approving an engineering change is a PLM act, and UQMES
    # does no PLM (user, 2026-10-12; CLAUDE.md's product boundary). Nothing in the
    # codebase requests this type — only the enum member references it, and that
    # stays. Process change is PCR_APPROVAL -> PCO_APPROVAL -> PCN_RELEASE.
    {
        # Certifying someone on UQMES itself: a trainee finishes a role track, a
        # supervisor writes the TrainingRecord, and the `training_record` report
        # prints the evidence with its Employee / Trainer / Supervisor signatures.
        # QA Manager approves because QA owns the training matrix and competence
        # evidence (ISO 9001 7.2) — the trainer delivers, somebody else attests.
        # `allow_self_approval` stays False for exactly that reason.
        #
        # NOTE: currently inert. Nothing raises a TRAINING_CERT approval yet, so
        # this reserves the slot rather than enforcing anything. Wiring it means a
        # service requesting one when a training record is created.
        "template_name": "Training Certification Approval",
        "approval_type": "TRAINING_CERT",
        "auto_assign_by_role": "QA Manager",
        "approval_flow_type": "ANY",
        "delegation_policy": "OPTIONAL",
        "approval_sequence": "PARALLEL",
        "allow_self_approval": False,
        "default_due_days": 10,
        "escalation_days": 5,
        "default_groups_names": ["QA Manager", "Document Controller"],
    },
    {
        "template_name": "Process Approval",
        "approval_type": "PROCESS_APPROVAL",
        "auto_assign_by_role": "QA Manager",
        # Either group's first approval decides it (user decision 2026-10-29) — since
        # sequential approvals became stages, SEQUENTIAL here would need both groups.
        "approval_flow_type": "ANY",
        "delegation_policy": "OPTIONAL",
        "approval_sequence": "PARALLEL",
        "allow_self_approval": False,
        "default_due_days": 7,
        "escalation_days": 3,
        "default_groups_names": ["QA Manager", "Production Manager"],
        "description": "Approval for manufacturing process definitions before production use",
    },
    {
        "template_name": "PCR Approval",
        "approval_type": "PCR_APPROVAL",
        "auto_assign_by_role": "QA Manager",
        "approval_flow_type": "ALL_REQUIRED",
        "delegation_policy": "OPTIONAL",
        "approval_sequence": "SEQUENTIAL",
        "allow_self_approval": False,
        "default_due_days": 7,
        "escalation_days": 3,
        "default_groups_names": ["QA Manager", "Production Manager"],
        "description": "Approval for process change requests before they become orders",
    },
    {
        "template_name": "PCO Approval",
        "approval_type": "PCO_APPROVAL",
        # Production, not QA. The PCR asks "is this change sound?" — a quality
        # judgement. The PCO carries affected in-flight work orders and an
        # effective date, so it asks "when can the floor absorb it?", which is
        # production's call. Routing both to QA would have QA approving its own
        # request twice and lose the separation the three stages exist for.
        "auto_assign_by_role": "Production Manager",
        "approval_flow_type": "ALL_REQUIRED",
        "delegation_policy": "OPTIONAL",
        "approval_sequence": "SEQUENTIAL",
        "allow_self_approval": False,
        "default_due_days": 5,
        "escalation_days": 2,
        "default_groups_names": ["QA Manager", "Production Manager"],
        "description": "Approval for process change orders before implementation",
    },
    {
        # The third leg of change control, seeded for completeness — NOT because
        # anything requires it. Corrected 2026-10-13: an earlier version of this
        # comment claimed a tenant without it "could approve a change and then
        # stall at the notice". That stall does not exist. `release_pcn`
        # (services/change_control/process_change.py:781-810) checks only DRAFT
        # status and the segregation-of-duties rule against the PCO approver; it
        # never looks up an approval template. PCR_APPROVAL and PCO_APPROVAL ARE
        # looked up and do refuse without a template — PCN_RELEASE is not.
        # process_change.py:23 calls it a "future PCN_RELEASE workflow"; the seed
        # is here so the template exists if that workflow lands.
        "template_name": "PCN Release",
        "approval_type": "PCN_RELEASE",
        "auto_assign_by_role": "Document Controller",
        "approval_flow_type": "ALL_REQUIRED",
        "delegation_policy": "OPTIONAL",
        "approval_sequence": "PARALLEL",
        "allow_self_approval": False,
        "default_due_days": 3,
        "escalation_days": 2,
        "default_groups_names": ["Document Controller", "QA Manager"],
        "description": "Release of a process change notice to the floor",
    },
    {
        "template_name": "CAPA Approval",
        "approval_type": "CAPA_APPROVAL",
        "auto_assign_by_role": "QA Manager",
        "approval_flow_type": "ALL_REQUIRED",
        "delegation_policy": "OPTIONAL",
        "approval_sequence": "PARALLEL",
        "allow_self_approval": False,
        "default_due_days": 5,
        "escalation_days": 2,
        "default_groups_names": ["QA Manager"],
        "description": "Generic CAPA approval used by the post_save signal regardless of severity",
    },
]


# =============================================================================
# SEEDING FUNCTIONS
# =============================================================================

def seed_document_types(tenant=None, update_existing: bool = False) -> dict:
    """
    Seed default document types for a tenant.

    Args:
        tenant: Tenant instance. If None, seeds without tenant (legacy mode).
        update_existing: If True, update existing records with new values.

    Returns:
        dict with 'created', 'updated', 'skipped', 'errors' counts and lists
    """
    from Tracker.models import DocumentType

    results = {
        'created': 0,
        'updated': 0,
        'skipped': 0,
        'errors': [],
        'details': [],
    }

    with transaction.atomic():
        for dt in DOCUMENT_TYPES:
            try:
                # Filter by tenant if provided
                filter_kwargs = {'code': dt["code"]}
                if tenant:
                    filter_kwargs['tenant'] = tenant

                existing = DocumentType.objects.filter(**filter_kwargs).first()  # tenant-safe: filter_kwargs includes tenant when provided (see above)

                if existing:
                    if update_existing:
                        for key, value in dt.items():
                            setattr(existing, key, value)
                        existing.save()
                        results['updated'] += 1
                        results['details'].append(f"Updated: {dt['code']}")
                    else:
                        results['skipped'] += 1
                else:
                    create_data = dict(dt)
                    if tenant:
                        create_data['tenant'] = tenant
                    # tenant-safe: create_data carries tenant above when provided; seed-without-tenant is legacy
                    DocumentType.objects.create(**create_data)
                    results['created'] += 1
                    results['details'].append(f"Created: {dt['code']}")

            except Exception as e:
                results['errors'].append(f"{dt['code']}: {str(e)}")

    return results


def seed_approval_templates(tenant=None, update_existing: bool = False) -> dict:
    """
    Seed default approval templates for a tenant.

    Args:
        tenant: Tenant instance. If None, seeds without tenant (legacy mode).
        update_existing: If True, update existing records with new values.

    Returns:
        dict with 'created', 'updated', 'skipped', 'errors' counts and lists
    """
    from Tracker.models import ApprovalTemplate

    results = {
        'created': 0,
        'updated': 0,
        'skipped': 0,
        'errors': [],
        'details': [],
    }

    with transaction.atomic():
        for t in APPROVAL_TEMPLATES:
            try:
                # Extract M2M field before processing
                group_names = t.get("default_groups_names", [])

                # Filter by tenant if provided
                filter_kwargs = {'approval_type': t["approval_type"]}
                if tenant:
                    filter_kwargs['tenant'] = tenant

                # tenant-safe: filter_kwargs includes tenant above when provided
                existing = ApprovalTemplate.objects.filter(**filter_kwargs).first()

                if existing:
                    if update_existing:
                        for key, value in t.items():
                            if key not in ("default_groups_names", "description"):
                                setattr(existing, key, value)
                        existing.save()

                        # Update M2M (TenantGroup requires tenant filtering)
                        if tenant and group_names:
                            groups = preset_groups_named(tenant, group_names)  # built-ins by key
                            existing.default_groups.set(groups)

                        results['updated'] += 1
                        results['details'].append(f"Updated: {t['approval_type']}")
                    else:
                        results['skipped'] += 1
                else:
                    # Create without M2M field and description (not a model field)
                    create_data = {k: v for k, v in t.items() if k not in ("default_groups_names", "description")}
                    if tenant:
                        create_data['tenant'] = tenant
                    # A starter is its type's default (one per type, 2026-10-29).
                    create_data['is_default'] = True
                    template = ApprovalTemplate.objects.create(**create_data)  # tenant-safe: create_data carries the tenant (set above)

                    # Set M2M (TenantGroup requires tenant filtering)
                    if tenant and group_names:
                        groups = preset_groups_named(tenant, group_names)  # built-ins by key
                        template.default_groups.set(groups)

                    results['created'] += 1
                    results['details'].append(f"Created: {t['approval_type']}")

            except Exception as e:
                results['errors'].append(f"{t.get('approval_type', 'unknown')}: {str(e)}")

    return results


def seed_all_defaults(tenant=None, update_existing: bool = False) -> dict:
    """
    Seed all default data for a tenant.

    Args:
        tenant: Tenant instance. If None, seeds without tenant (legacy mode).
        update_existing: If True, update existing records with new values.

    Returns:
        dict with results for each category
    """
    return {
        'document_types': seed_document_types(tenant, update_existing),
        'approval_templates': seed_approval_templates(tenant, update_existing),
    }


def seed_own_company(tenant) -> dict:
    """Create a Companies row representing the tenant's own organization.

    `User.parent_company` points at Companies, and its help text frames it as
    the company a portal user represents -- but internal staff also need
    something to point at, and on a fresh tenant the Companies table is empty,
    so the field offers nothing to select. Seeding the organization itself gives
    a real FK target rather than special-casing the form, and it participates in
    the supplier-qualification and HubSpot machinery like any other row.

    Named from the tenant so it reads correctly per install. Idempotent by name:
    re-running (or a later `setup_defaults`) will not duplicate it, and an
    admin's rename is left alone.
    """
    from Tracker.models import Companies

    # Scoped on `tenant` explicitly, not left to SecureManager: this runs during
    # tenant bootstrap, where the ContextVar holds whatever tenant the calling
    # request or command was in -- not necessarily the one being seeded. Without
    # this the row lands in, or is matched against, the wrong tenant.
    _, created = Companies.objects.get_or_create(
        tenant=tenant,
        name=tenant.name,
        # Both, named (ruling 2026-12-03: no type assumed; the own company stays both,
        # decision 10/19).
        defaults={'description': f"{tenant.name} - own organization",
                  'is_customer': True, 'is_supplier': True},
    )
    return {'created': 1 if created else 0, 'skipped': 0 if created else 1}


def seed_reference_data_for_tenant(tenant) -> dict:
    """
    Seed all reference data for a new tenant.

    This is the main entry point called when a tenant is created.
    Includes: document types, approval templates, and any future reference data.

    Args:
        tenant: Tenant instance (required)

    Returns:
        dict with results for each category
    """
    if not tenant:
        raise ValueError("Tenant is required for reference data seeding")

    results = {
        'document_types': seed_document_types(tenant=tenant, update_existing=False),
        'approval_templates': seed_approval_templates(tenant=tenant, update_existing=False),
        'own_company': seed_own_company(tenant=tenant),
    }

    # Log summary
    total_created = sum(r.get('created', 0) for r in results.values())
    logger.info(f"Seeded {total_created} reference data records for tenant {tenant.slug}")

    return results
