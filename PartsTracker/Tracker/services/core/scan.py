"""What a scanned code is.

A handheld scanner is a keyboard: it types the code and presses Enter. So scanning
needs no driver — only one place that turns whatever was typed into the thing it names.
That place is here, and every scan field asks it.

A code can be:
- one of our own URLs, from a label's QR code — the path is the answer (a lot's page,
  a location's, a unit's — the part ID label — or a work order's: the traveler and the
  pick list);
- ``LOC:<code or name>``, from a location label;
- a lot number, a serial (part ERP id), a work-order number, or a location code or
  name, matched exactly (case-insensitive), tried in that order.

Supplier barcodes are deliberately not parsed (decided 2026-09-30: too varied to trust).
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlparse

from Tracker.services.mes.locations import LOCATION_PREFIX, find_location

_LOT_PATH = re.compile(r"^/production/material-lots/([0-9a-f-]{36})/?$", re.I)
_LOCATION_PATH = re.compile(r"^/production/locations/([^/]+)/?$", re.I)
# The part ID label's QR: the unit's own page.
_PART_PATH = re.compile(r"^/details/parts/([0-9a-f-]{36})/?$", re.I)
# The traveler's and the pick list's QR: the work order's page.
_WORK_ORDER_PATH = re.compile(r"^/workorder/([0-9a-f-]{36})/?$", re.I)


def _frontend_host() -> str:
    """This deployment's frontend host[:port], with or without a scheme in the setting."""
    from django.conf import settings
    url = (getattr(settings, "FRONTEND_URL", "") or "").strip()
    return urlparse(url if "://" in url else f"//{url}").netloc.lower()


def _work_order(wo) -> dict:
    return {"kind": "WORK_ORDER", "id": str(wo.id), "label": wo.ERP_id, "detail": "",
            "path": f"/workorder/{wo.id}", "item_id": None}


def _part(part) -> dict:
    return {"kind": "PART", "id": str(part.id), "label": part.ERP_id,
            "detail": part.part_type.name if part.part_type_id else "",
            "path": f"/workorder/{part.work_order_id}" if part.work_order_id else "",
            "item_id": str(part.part_type_id) if part.part_type_id else None,
            "work_order_id": str(part.work_order_id) if part.work_order_id else None}


def _lot(lot) -> dict:
    return {"kind": "LOT", "id": str(lot.id), "label": lot.lot_number,
            "detail": lot.item_name or "", "path": f"/production/material-lots/{lot.id}",
            "item_id": str(lot.material_id or lot.material_type_id or "") or None}


def _location(loc) -> dict | None:
    if loc is None:
        return None
    return {"kind": "LOCATION", "id": str(loc.id), "label": loc.name, "detail": loc.description or "",
            "path": f"/production/locations/{loc.id}", "item_id": None}


def resolve_scan(tenant, code: str) -> dict | None:
    """What ``code`` names in ``tenant``, or None."""
    from Tracker.models import MaterialLot, Parts, WorkOrder

    text = (code or "").strip()
    if not text:
        return None

    is_url = text.lower().startswith(("http://", "https://"))
    # A label printed where FRONTEND_URL has no scheme ("host:port/path") encodes the
    # address without one. Read it as a URL only when its host is this deployment's own
    # (so junk typed before a scan — "…NOT-A-THING-99localhost:5173/details/…" — isn't
    # taken as a host) and its path is one of our label paths; a lot number or serial
    # that happens to hold a slash is still looked up.
    path = ""
    if is_url:
        path = urlparse(text).path
    elif "/" in text:
        bare = urlparse(f"//{text}")
        if bare.netloc and bare.netloc.lower() == _frontend_host():
            path = bare.path
    m = _LOT_PATH.match(path)
    if m:
        lot = MaterialLot.objects.filter(tenant=tenant, id=m.group(1)).first()  # tenant-safe: explicit tenant filter
        return _lot(lot) if lot is not None else None
    m = _PART_PATH.match(path)
    if m:
        part = (Parts.objects.filter(tenant=tenant, id=m.group(1))  # tenant-safe: explicit tenant filter
                .select_related("part_type").first())
        return _part(part) if part is not None else None
    m = _WORK_ORDER_PATH.match(path)
    if m:
        wo = WorkOrder.objects.filter(tenant=tenant, id=m.group(1)).first()  # tenant-safe: explicit tenant filter
        return _work_order(wo) if wo is not None else None
    m = _LOCATION_PATH.match(path)
    if m:
        # By id; a label printed before locations were records carries the name.
        return _location(find_location(tenant, unquote(m.group(1))))
    if is_url:
        return {"kind": "URL", "id": "", "label": path, "detail": "", "path": path, "item_id": None}

    if text.upper().startswith(LOCATION_PREFIX):
        return _location(find_location(tenant, text))

    lot = (MaterialLot.objects.filter(tenant=tenant, archived=False, lot_number__iexact=text)  # tenant-safe: explicit tenant filter
           .select_related("material", "material_type").first())
    if lot is not None:
        return _lot(lot)
    # A returned unit has two rows under one serial — as it shipped, and as it came back
    # (customer returns, 2026-11-30): the scan opens the live one, the row not returned
    # as anything, newest first.
    from django.db.models import Exists, OuterRef
    came_back = Parts.objects.filter(returned_from=OuterRef("pk"))  # tenant-safe: correlated to a tenant-filtered part
    part = (Parts.objects.filter(tenant=tenant, archived=False, ERP_id__iexact=text)  # tenant-safe: explicit tenant filter
            .select_related("part_type").annotate(_came_back=Exists(came_back))
            .order_by("_came_back", "-created_at").first())
    if part is not None:
        return _part(part)
    wo = WorkOrder.objects.filter(tenant=tenant, archived=False, ERP_id__iexact=text).first()  # tenant-safe: explicit tenant filter
    if wo is not None:
        return _work_order(wo)
    loc = find_location(tenant, text)
    if loc is not None:
        return _location(loc)
    # Typed by hand, part of a number: answer only when exactly one work order fits.
    near = list(WorkOrder.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, archived=False, ERP_id__icontains=text)[:2])
    if len(near) == 1:
        return _work_order(near[0])
    return None
