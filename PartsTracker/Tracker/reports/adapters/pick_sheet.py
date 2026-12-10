"""
Pick Sheet adapter — the shelf sweep.

The first of the two material documents, and the one that saves the legs:
everything to be pulled from stores for the next N hours, one row per MATERIAL
across every job, ordered by where it lives.

It is not a rival to the Kit Sheet, it is the other half of the same round:

    Pick Sheet   -> pull, by material, one trip per bin        (this document)
    Kit Sheet    -> sort and deliver, by kit, one per bench    (staging_list)

Batch-picking a material once for six jobs beats six walks to the same bin. The
entire price of that is sortation, which is why every row prints its `drops` —
the kits each portion belongs to. A picker holding 200 seals and no split has been
made faster at the cost of being unable to finish.

Note on traceability: because batching commingles, the lot a unit actually received
is recorded at the SORT (on the Kit Sheet), not here. This sheet names the lots the
combined draw will take; it does not claim which kit got which lot.
"""
from __future__ import annotations

import datetime
from typing import Optional

from pydantic import BaseModel, Field
from rest_framework import serializers

from Tracker.reports.adapters.base import ReportAdapter
from Tracker.services.core.clock import tenant_today


class PickDrop(BaseModel):
    """Where one portion of a material row is going — the sortation instruction."""
    qty: str
    station: str
    erp_id: str
    step_name: str
    staged: bool
    # An optional share: "up to N, expected M" (E3, U2).
    optional: bool = False
    expected: str = ""


class PickSheetRow(BaseModel):
    """One material to pull, totalled across every job in the window."""
    material: str
    qty: str
    storage_location: str
    lots: str
    is_short: bool
    short_qty: str
    # Wholly optional (nothing in it owed): "up to N, expected M", never short (E3).
    optional: bool = False
    expected: str = ""
    drops: list[PickDrop] = Field(default_factory=list)


class PickSheetContext(BaseModel):
    window_hours: int
    window_from: str
    window_to: str
    station_filter: str          # "" when every station is included
    is_stale: bool
    note: str                    # e.g. "No active schedule" — empty when there's a plan
    rows: list[PickSheetRow] = Field(default_factory=list)
    unmapped: list[str] = Field(default_factory=list)
    total_lines: int
    total_short: int
    total_kits: int
    tenant_name: str
    generated_date: datetime.date


class PickSheetParamsSerializer(serializers.Serializer):
    """Station and window both optional — a picker printing "the next shift" should
    not have to fill in a form."""
    work_center = serializers.UUIDField(required=False, allow_null=True)
    hours = serializers.IntegerField(required=False, min_value=1, max_value=72)


class PickSheetAdapter(ReportAdapter):
    """Renders the consolidated shelf pull for a time window."""

    name = "pick_sheet"
    title = "Pick Sheet"
    template_path = "pick_sheet.typ"
    context_model_class = PickSheetContext
    param_serializer_class = PickSheetParamsSerializer

    def build_context(self, validated_params, user, tenant) -> PickSheetContext:
        from Tracker.models import WorkCenter
        from Tracker.services.mes.staging import consolidated_pick

        wc_id = validated_params.get("work_center")
        hours = validated_params.get("hours") or 8
        data = consolidated_pick(tenant, str(wc_id) if wc_id else None, hours)

        station_name = ""
        if wc_id:
            # tenant-safe: explicit tenant filter (defense-in-depth)
            wc = WorkCenter.objects.filter(tenant=tenant, id=wc_id).first()
            station_name = wc.name if wc else ""

        def _fmt_dt(value) -> str:
            # On the plant's clock: an aware UTC time printed as-is (supply round 1, S10).
            if not value:
                return ""
            from django.utils import timezone as _tz
            from Tracker.services.core.clock import plant_tz
            if _tz.is_aware(value):
                value = _tz.localtime(value, plant_tz(tenant))
            return value.strftime("%b %d %H:%M")

        rows = [
            PickSheetRow(
                material=r["material"],
                qty=_num(r["needed"]),
                storage_location=r["storage_location"],
                # Each lot with its own location and quantity (U1); the row's location
                # above is the first lot's, which the walk is ordered by.
                lots=r.get("pick") or "",
                is_short=r["short"] > 0,
                short_qty=_num(r["short"]) if r["short"] > 0 else "",
                optional=bool(r.get("optional")),
                expected=_num(r["expected"]) if r.get("expected") is not None else "",
                drops=[
                    PickDrop(qty=_num(d["qty"]), station=d["station"],
                             erp_id=d["erp_id"], step_name=d["step_name"],
                             staged=d["staged"], optional=bool(d.get("optional")),
                             expected=(_num(d["expected"]) if d.get("expected") is not None
                                       else ""))
                    for d in r["drops"]
                ],
            )
            for r in data.get("materials", [])
        ]

        kits = {(d.erp_id, d.step_name) for r in rows for d in r.drops}

        return PickSheetContext(
            window_hours=data["window_hours"],
            window_from=_fmt_dt(data["from"]),
            window_to=_fmt_dt(data["to"]),
            station_filter=station_name,
            is_stale=bool(data["is_stale"]),
            note=data.get("note") or "",
            rows=rows,
            unmapped=[f"{u['erp_id']} — {', '.join(u['components'])}"
                      for u in data.get("unmapped", [])],
            total_lines=len(rows),
            total_short=sum(1 for r in rows if r.is_short),
            total_kits=len(kits),
            tenant_name=tenant.name,
            generated_date=tenant_today(tenant),
        )

    def get_filename(self, validated_params) -> str:
        return f"pick_sheet_{tenant_today():%Y%m%d}.pdf"


from Tracker.reports.adapters.base import quantity_text as _num  # noqa: E402 — the one formatter
