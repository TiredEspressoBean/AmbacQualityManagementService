"""
Documents aggregate services.

Documents is a VERSIONED model — any future content-changing service here
must route through `document.create_new_version(**updates)`, not raw `.save()`.
State-transition-only changes (status field flips on an existing version) may
use `.save()` directly.

Plain functions; no service class.
"""
from __future__ import annotations

import json
import logging
import os
from django.utils import timezone

from Tracker.services.core.clock import tenant_today


# =========================================================================
# Release / lifecycle transitions
# =========================================================================

def releases_without_approval(document) -> bool:
    """Whether this document's type puts it in force without an approval: such a
    draft is released directly (user decision 2026-10-28, B17). A document with no
    type is treated as controlled — it goes through approval."""
    return bool(document.document_type and not document.document_type.requires_approval)


def release_document(document, user, effective_date=None):
    """Flip an approved document — or a draft of a type that needs no approval — to
    RELEASED and calculate compliance dates.

    Pure status transition on the existing version — no content fields change,
    so `.save()` is correct here (no `create_new_version` needed).

    Raises:
        ValueError: document is neither APPROVED nor a no-approval-type DRAFT.
    """
    from django.db import transaction

    # Only the current revision is released: releasing an older one (v2 after v3 was
    # drafted) put a superseded revision in force (change-control hunt round 3, 7).
    if not getattr(document, 'is_current_version', True):
        raise ValueError(f"v{document.version} has been revised; release the current revision.")
    if not (document.status == 'APPROVED'
            or (document.status == 'DRAFT' and releases_without_approval(document))):
        if document.status == 'DRAFT':
            raise ValueError("This document's type requires approval. Must be approved before "
                             "release — submit it for approval first.")
        raise ValueError(
            f"Cannot release document with status {document.status}. Must be approved."
        )

    with transaction.atomic():
        document.status = 'RELEASED'
        document.calculate_compliance_dates(effective_date)
        document.save()
        # A new revision supersedes the one in force: two released revisions of one
        # document invite use of the old one (ISO 9001 7.5.3). Retention dates stay.
        for earlier in document.get_version_history():
            if earlier.pk != document.pk and earlier.version < document.version \
                    and earlier.status == 'RELEASED':
                mark_document_obsolete(earlier, user)


def discard_document(document) -> None:
    """Delete (archive) a document. A discarded draft revision hands "current" back to
    the version it was made from, so the document doesn't read as having none in force."""
    from django.db import transaction
    from Tracker.services.core.versioning import hand_back_current
    with transaction.atomic():
        if document.status == 'DRAFT':
            hand_back_current(document)
        document.delete()


def superseded_by_version(document):
    """The later revision that replaced an obsolete document, or None (obsoleted
    with nothing to replace it, or not obsolete at all)."""
    if document.status != 'OBSOLETE':
        return None
    for later in document.get_version_history():
        if later.version > document.version and later.status in ('RELEASED', 'OBSOLETE'):
            return later.version
    return None


def mark_document_obsolete(document, user):
    """Mark a released or approved document as obsolete.

    Pure status transition — sets status and obsolete_date on the existing
    version. No content fields change, so `.save()` is correct.

    Raises:
        ValueError: document is not in APPROVED or RELEASED status.
    """
    if document.status not in ('APPROVED', 'RELEASED'):
        raise ValueError(
            f"Cannot obsolete document with status {document.status}."
        )

    document.status = 'OBSOLETE'
    document.obsolete_date = tenant_today(document.tenant)
    document.save()


def reinstate_document(document, user, reason: str):
    """A document made obsolete by mistake: the document controller puts it back in
    force, if nothing replaced it (user decision 2026-10-26, Corrections #45). Back to
    RELEASED if it had been released (it has an effective date), else APPROVED. The
    obsolete date clears; the change and its reason are kept as an edit of `status`.

    Pure status transition — `.save()` is correct.

    Raises:
        ValueError: no reason, not obsolete, or a later revision replaced it.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the document is being reinstated.")
    if document.status != 'OBSOLETE':
        raise ValueError(f"Only an obsolete document can be reinstated; this one is {document.status}.")
    if superseded_by_version(document) is not None:
        raise ValueError(
            f"Revision {superseded_by_version(document)} replaced this one — it stays obsolete. "
            "Revise the current revision instead.")
    back_to = 'RELEASED' if document.effective_date else 'APPROVED'
    RecordEdit.objects.create(
        tenant=document.tenant, content_type=ContentType.objects.get_for_model(document.__class__),
        object_id=document.id, field_name='status', old_value='OBSOLETE', new_value=back_to,
        reason=reason, edited_by=user)
    document.status = back_to
    document.obsolete_date = None
    document.save()
    return document


def submit_document_for_approval(document, user):
    """Submit a draft document into the approval workflow.

    Looks up the appropriate ApprovalTemplate (from document_type or the
    tenant-default DOCUMENT_RELEASE template), creates an ApprovalRequest via
    `ApprovalRequest.create_from_template`, then flips the document status to
    UNDER_REVIEW.

    Status flip only — no content fields change — so `.save()` is correct.

    Raises:
        ValueError: document not in DRAFT, type does not require approval,
                    or no template found.

    Returns:
        ApprovalRequest
    """
    from Tracker.models.core import ApprovalRequest, ApprovalTemplate

    if document.status != 'DRAFT':
        raise ValueError(
            f"Cannot submit document with status {document.status}. Must be draft."
        )

    if releases_without_approval(document):
        raise ValueError(
            f"Document type '{document.document_type.name}' does not require approval. "
            "Release it directly."
        )

    template = None
    if document.document_type and document.document_type.approval_template:
        template = document.document_type.approval_template
    else:
        # The default DOCUMENT_RELEASE template (a type may have several; user
        # decision 2026-10-29).
        template = ApprovalTemplate.default_for('DOCUMENT_RELEASE')
        if template is None:
            raise ValueError(
                "DOCUMENT_RELEASE approval template not found. "
                "Please configure approval templates."
            )

    approval_request = ApprovalRequest.create_from_template(
        content_object=document,
        template=template,
        requested_by=user,
        reason=f"Document Release: {document.file_name}",
    )

    document.status = 'UNDER_REVIEW'
    document.save(update_fields=['status'])

    return approval_request


# =========================================================================
# Parent-version cloning
# =========================================================================

# Fields rewritten (not carried) when a Document is cloned onto a new
# parent version. Identity, GFK target, and soft-delete state always reset
# — the clone is a fresh row in its own version chain attached to the new
# parent. The document's own revision narrative (`change_justification`)
# does NOT carry: this is a re-attachment, not a content revision.
#
# Everything NOT listed here carries forward — crucially the approval
# lifecycle (`status`, `approved_by`, `approved_at`) and the
# approval-linked compliance dates (`effective_date`, `review_date`,
# `obsolete_date`, `retention_until`). An unchanged document stays
# APPROVED with its approver and dates intact, so revving the parent
# spec does not force re-signing identical attachments. The `file` field
# is also carried — it holds the storage path string, so the clone shares
# the same stored blob (no re-upload); a genuine file replacement later
# writes a fresh key via `upload_to`.
_DOCUMENT_VERSION_RESET_FIELDS = frozenset({
    'id', 'created_at', 'updated_at',
    'archived', 'deleted_at',
    'version', 'previous_version', 'is_current_version',
    'object_id',
    'change_justification',
})


def clone_current_documents(*, source, target):
    """Clone every current Document attached to `source` onto `target`.

    Used when a versioned composite parent (Process, Step, …) creates a
    new version: the new parent row gets its own Document rows so each
    historical version keeps a complete attachment set. Each clone:

    - **shares the source's stored file** — the `file` FieldFile carries
      its storage-path string forward, so both rows point at the same
      blob. No bytes are re-read or re-uploaded. When the new version's
      file is genuinely replaced later, the upload path writes a fresh
      key and the versions diverge naturally.
    - is a **fresh Document row in its own version chain** (new id,
      `previous_version` cleared — or the cloned revision in force behind it) attached
      to `target` via GFK, keeping its source's version number.
    - **carries the approval lifecycle forward unchanged** — an unchanged
      document stays in its current status (e.g. APPROVED) with approver
      and compliance dates intact. Revving the parent does not reset
      identical attachments to DRAFT or demand re-approval.

    `source` and `target` must be instances of the same model; the GFK
    content type is derived from `source`.

    Returns the list of created Document clones (may be empty).
    """
    from django.contrib.contenttypes.models import ContentType

    from Tracker.models import Documents

    ct = ContentType.objects.get_for_model(type(source))
    # tenant-safe: scoped via the source content_type/object_id GFK
    source_docs = Documents.objects.active_current().filter(
        content_type=ct,
        object_id=source.pk,
    )

    def _clone(doc, **overrides):
        clone_data = {
            f.name: getattr(doc, f.name)
            for f in Documents._meta.fields
            if f.name not in _DOCUMENT_VERSION_RESET_FIELDS and not f.auto_created
        }
        clone_data['object_id'] = target.pk
        if clone_data.get('status') == 'UNDER_REVIEW':
            # Its review request stays with the original: a clone under review had no
            # request behind it and was stranded. The new version's copy is a draft, to
            # be submitted for it (change-control hunt round 2, K5).
            clone_data['status'] = 'DRAFT'
        clone_data.update(overrides)
        # tenant-safe: clone_data carries the tenant FK from the source doc.
        clone = Documents.objects.create(**clone_data)
        # Carry the source doc's secondary links onto the clone so the new
        # parent version starts with the same association set as the primary
        # GFK already does.
        clone_document_links(source_document=doc, target_document=clone)
        return clone

    cloned = []
    for doc in source_docs:
        # A current revision not in force (draft, in review, approved but not released —
        # Documents.is_in_force, the rule in_force() reads): the revision in force behind
        # it comes too, as the clone's predecessor — cloned alone, the new process version
        # had no released document at all (change-control round 5, 11; round 6, 2).
        # Each clone keeps its source's version number, so releasing the draft clone
        # obsoletes its released predecessor and superseded_by_version reads the chain
        # (round 6, 1): reset to v1 both, two revisions stayed in force.
        released = None
        if not doc.is_in_force:
            prior, seen = doc.previous_version, set()
            while prior is not None and prior.pk not in seen:
                seen.add(prior.pk)
                if prior.is_in_force:
                    released = _clone(prior, is_current_version=False, version=prior.version)
                    cloned.append(released)
                    break
                prior = prior.previous_version
        cloned.append(_clone(doc, version=doc.version,
                             **({'previous_version': released} if released else {})))
    return cloned


# =========================================================================
# Multi-target association (DocumentLink)
# =========================================================================
#
# A Document's *primary* owner is its own `content_type`/`object_id` GFK.
# These helpers manage *additional* associations via `DocumentLink` and never
# touch the primary GFK. Soft-delete (`archived`) is the system convention, so
# detach archives the link and attach revives an archived one rather than
# colliding with the partial unique constraint.

def attach_document_to(document, target):
    """Associate `document` with an additional `target` entity.

    Idempotent and revive-aware:
    - a live link to `target` already exists → returns it unchanged;
    - a soft-deleted link exists → restores and returns it;
    - otherwise creates a new link.

    The document's primary GFK (`content_object`) is never modified.

    Returns the DocumentLink.
    """
    from django.contrib.contenttypes.models import ContentType

    from Tracker.models import DocumentLink

    ct = ContentType.objects.get_for_model(type(target))
    # tenant-safe: `.objects` auto-scopes to the current tenant, so we never
    # match or revive a link belonging to another tenant.
    existing = DocumentLink.objects.filter(
        document=document, content_type=ct, object_id=str(target.pk),
    ).first()
    if existing is not None:
        if existing.archived:
            existing.restore()
        return existing
    return DocumentLink.objects.create(
        document=document, content_type=ct, object_id=str(target.pk),
    )


def detach_document_from(document, target):
    """Remove the secondary link from `document` to `target`.

    Soft-deletes (archives) the link to preserve the audit trail — consistent
    with the rest of the system. No-op if no live link exists. Never affects
    the primary GFK. Returns the number of links archived.
    """
    from django.contrib.contenttypes.models import ContentType

    from Tracker.models import DocumentLink

    ct = ContentType.objects.get_for_model(type(target))
    count = 0
    # tenant-safe: `.objects` auto-scopes to the current tenant.
    for link in DocumentLink.objects.filter(
        document=document, content_type=ct, object_id=str(target.pk), archived=False,
    ):
        link.delete()  # SecureModel.delete() is a soft delete
        count += 1
    return count


def linked_document_ids(content_type, object_id):
    """Ids of documents *linked* (secondary) to a single (content_type, object_id) target.

    The shared primitive behind the link-aware reads: the customer access
    filter, `documents_attached_to`, and the documents list FilterSet all need
    "which documents point here via a live DocumentLink". Returns a list (the
    querysets that consume it `__in` against it, and evaluating once avoids a
    correlated subquery). tenant-safe: `.objects` auto-scopes.
    """
    from Tracker.models import DocumentLink

    return list(
        DocumentLink.objects.filter(  # tenant-safe: .objects auto-scopes
            content_type=content_type, object_id=str(object_id), archived=False,
        ).values_list('document_id', flat=True)
    )


def documents_attached_to(target):
    """Return all Documents attached to `target` — primary GFK *or* link.

    Deduplicated. Tenant-scoped via `.objects`. Does not filter by archived
    document state or version; callers chain `.active()` / `.for_user()` /
    `.current_versions()` as needed (same contract as a plain GFK query).
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Q

    from Tracker.models import Documents

    ct = ContentType.objects.get_for_model(type(target))
    return Documents.objects.filter(  # tenant-safe: .objects auto-scopes
        Q(content_type=ct, object_id=str(target.pk))
        | Q(id__in=linked_document_ids(ct, target.pk))
    ).distinct()


def documents_attached_to_many(model, ids) -> dict:
    """`documents_attached_to` for many targets of one model in two queries: a list
    page asking per row paid two queries a row. Returns {str(id): [Document, …]} in
    the Documents ordering, every id present."""
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Q

    from Tracker.models import DocumentLink, Documents

    keys = [str(i) for i in ids]
    out = {k: [] for k in keys}
    if not keys:
        return out
    ct = ContentType.objects.get_for_model(model)
    linked = {}
    for object_id, document_id in DocumentLink.objects.filter(  # tenant-safe: .objects auto-scopes
            content_type=ct, object_id__in=keys, archived=False).values_list('object_id', 'document_id'):
        linked.setdefault(document_id, set()).add(object_id)
    docs = Documents.objects.filter(  # tenant-safe: .objects auto-scopes
        Q(content_type=ct, object_id__in=keys) | Q(id__in=list(linked))
    ).distinct()
    for doc in docs:
        targets = set(linked.get(doc.id, ()))
        if doc.content_type_id == ct.id and doc.object_id in out:
            targets.add(doc.object_id)
        for t in targets:
            out[t].append(doc)
    return out


def forward_target_links(*, old_target, new_target):
    """Carry inbound DocumentLinks from a superseded target onto its new version.

    When a versioned entity (PartType, Process, Step, …) is re-versioned, the
    primary-GFK documents attached to it are cloned onto the new version
    (`clone_current_documents`). This does the same for *secondary* links: every
    live DocumentLink pointing at `old_target` is copied to point at
    `new_target`, so a document linked to "this part type" stays associated as
    the part type revs. The old version keeps its links for history (copy, not
    move) — mirroring the primary-GFK clone semantics exactly.

    Idempotent per (document, new_target). Returns the links created on the new
    target. No-op when nothing points at `old_target`.
    """
    from django.contrib.contenttypes.models import ContentType

    from Tracker.models import DocumentLink

    ct = ContentType.objects.get_for_model(type(old_target))
    created = []
    # tenant-safe: `.objects` auto-scopes to the current tenant.
    for link in DocumentLink.objects.filter(
        content_type=ct, object_id=str(old_target.pk), archived=False,
    ):
        created.append(
            DocumentLink.objects.get_or_create(
                document=link.document, content_type=ct, object_id=str(new_target.pk),
            )[0]
        )
    return created


def clone_document_links(*, source_document, target_document):
    """Copy every live link from `source_document` onto `target_document`.

    Used when a document is carried forward to a new version (either its own
    re-version or a parent-version clone) so the new row starts with the same
    secondary associations as the primary GFK already does. Idempotent per
    target via `attach_document_to`. Returns the list of links on the target.
    """
    from Tracker.models import DocumentLink

    created = []
    # tenant-safe: `.objects` auto-scopes; clones stay within the tenant.
    for link in DocumentLink.objects.filter(document=source_document, archived=False):
        created.append(
            DocumentLink.objects.get_or_create(
                document=target_document,
                content_type=link.content_type,
                object_id=link.object_id,
            )[0]
        )
    return created


# =========================================================================
# Embedding
# =========================================================================

def embed_document_async(document):
    """Dispatch the Celery embedding task and return the AsyncResult.

    Callers inside a transaction must wrap with `transaction.on_commit` to
    avoid orphan tasks on rollback.
    """
    from Tracker.tasks import embed_document_async as _task
    return _task.delay(document.id)


def embed_document_inline(document) -> bool:
    """Synchronously embed a document's text content.

    Returns True if chunks were embedded, False if skipped.
    Prefer `embed_document_async` to avoid blocking requests.
    """
    from django.conf import settings
    from django.db import transaction
    from Tracker.ai_embed import embed_texts, chunk_text
    from Tracker.models.dms import DocChunk

    if not settings.AI_EMBED_ENABLED:
        return False

    # Through the storage, not a local path: on S3 a stored file has none.
    if not document.file or not document.file.storage.exists(document.file.name):
        return False
    if document.file.size > settings.AI_EMBED_MAX_FILE_BYTES:
        return False

    text = document._extract_text_from_file()
    if not text or not text.strip():
        return False

    chunks = chunk_text(
        text,
        max_chars=settings.AI_EMBED_CHUNK_CHARS,
        max_chunks=settings.AI_EMBED_MAX_CHUNKS,
    )
    if not chunks:
        return False

    vecs = embed_texts(chunks)
    assert len(vecs[0]) == settings.AI_EMBED_DIM

    rows = [
        DocChunk(
            doc=document,
            preview_text=t[:300],
            full_text=t,
            span_meta={"i": i},
            embedding=v,
        )
        for i, (t, v) in enumerate(zip(chunks, vecs))
    ]
    with transaction.atomic():
        DocChunk.objects.filter(doc=document).delete()
        DocChunk.objects.bulk_create(rows, batch_size=50)
        # A plain update, not a save: the save's signal queued the next embed, forever.
        document.ai_readable = True
        type(document).unscoped.filter(pk=document.pk).update(ai_readable=True)  # tenant-safe: this document's own row

    return True


# =========================================================================
# Access logging
# =========================================================================

def log_document_access(document, user, request=None, action_type='view'):
    """Log document access for compliance auditing.

    Writes to both django-auditlog (for UI) and the compliance logger (for SIEM).

    Args:
        document: Documents instance being accessed.
        user: User performing the access.
        request: Optional HTTP request for IP extraction.
        action_type: 'view' (metadata) or 'download' (file retrieval).
    """
    from Tracker.services.core.access_log import record_access

    remote_addr = None
    if request:
        # Trusted client IP (edge-set header, not spoofable X-Forwarded-For).
        from Tracker.throttling import get_client_ip
        remote_addr = get_client_ip(request)

    record_access(
        obj=document,
        user=user,
        action_type=f'document_{action_type}',
        remote_addr=remote_addr,
        payload={
            'file_name': document.file_name,
            'classification': document.classification,
            'itar_controlled': getattr(document, 'itar_controlled', False),
            'eccn': getattr(document, 'eccn', ''),
            'is_image': document.is_image,
            # Export-control posture of the accessor, not the document: this is
            # what an ITAR review asks about after the fact.
            'user_email': getattr(user, 'email', None),
            'user_us_person': getattr(user, 'us_person', False),
            'user_citizenship': getattr(user, 'citizenship', 'UNKNOWN'),
        },
    )


# =========================================================================
# Property auto-detection
# =========================================================================

def auto_detect_document_properties(document, file=None):
    """Inspect a file and return a dict of inferred field values.

    Does not mutate the document; callers apply the returned dict.
    Called during document creation to fill `is_image`, `file_name`, etc.

    Returns:
        dict of field-name → value.
    """
    from mimetypes import guess_type

    file = file or document.file
    if not file:
        return {}

    properties = {}
    mime_type, _ = guess_type(file.name)
    properties['is_image'] = mime_type and mime_type.startswith("image/")
    if not document.file_name:
        properties['file_name'] = file.name
    return properties


def link_target_refusal(user, content_type, object_id):
    """Why `user` may not link a document to (content_type, object_id), or None.

    One rule for every link — the document's own record and each one it's attached
    to: the record must be in the user's tenant and one they may see (its view_
    permission). An NCR needs view_ncr, a part view_parts. A link to something you
    can't open would surface it in the document's Links (user ruling 2026-11-18)."""
    model = content_type.model_class() if content_type is not None else None
    if model is None:
        return "That kind of record can't have documents."
    from django.core.exceptions import ValidationError
    try:
        # tenant-safe: `.objects` auto-scopes, so another tenant's record isn't found.
        found = model.objects.filter(pk=object_id).exists()
    except (ValueError, ValidationError):  # not even an id of that kind
        found = False
    if not found:
        return "That record was not found in your tenant."
    perm = f"view_{model._meta.model_name}"
    if user is not None and getattr(user, 'is_authenticated', False) and not user.has_tenant_perm(perm):
        name = str(model._meta.verbose_name)
        name = name if name.isupper() else name.lower()   # "NCR", but "order"
        # An acronym is said by its letters: "an NCR", "a CAPA".
        vowel_sound = name[:1] in "AEFHILMNORSX" if name.isupper() else name[:1] in "aeiou"
        article = "an" if vowel_sound else "a"
        return f"You can't link a document to {article} {name} you can't view."
    return None
