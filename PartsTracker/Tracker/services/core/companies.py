"""Companies as an import names them."""
from __future__ import annotations


def company_by_name(tenant, text: str):
    """The company `text` names (case-insensitive), or None for a blank: the live,
    current version — an edit makes a new version of the same company, and a deleted one
    isn't there. Raises ValueError when no company has the name, or more than one live
    company does (two companies, not two versions of one). The one rule every import
    uses to find a supplier, customer or owner by name."""
    from Tracker.models import Companies
    text = (text or "").strip()
    if not text:
        return None
    qs = Companies.objects.filter(  # tenant-safe: .objects auto-scopes; `tenant` narrows it when given
        name__iexact=text, archived=False, is_current_version=True)
    if tenant is not None:
        qs = qs.filter(tenant=tenant)
    found = list(qs[:2])
    if not found:
        raise ValueError(f"No company named '{text}'")
    if len(found) > 1:
        raise ValueError(f"More than one company named '{text}' — use its ID to say which")
    return found[0]
