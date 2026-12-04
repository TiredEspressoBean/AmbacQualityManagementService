import { useState } from "react";
import { useNavigate } from "@tanstack/react-router";
import { ModelEditorPage, createColumnHelper } from "@/pages/editors/ModelEditorPage";
import { StatusBadge } from "@/components/ui/status-badge";
import { enumLabel } from "@/lib/date-only";
import { Button } from "@/components/ui/button";
import type { Schema } from "@/lib/api/types";
import { useListMaterialLots } from "@/hooks/useListMaterialLots";
import { ExtendShelfLifeDialog } from "@/components/receiving/ExtendShelfLifeDialog";
import { LotHoldBadges, canExtend } from "@/components/receiving/lotStatus";

type Lot = Schema<"MaterialLot">;

const col = createColumnHelper<Schema<"MaterialLot">>();

// Queue = lots still needing a disposition: RECEIVED (inspection not yet started)
// + AWAITING_INSPECTION (in progress). `inspection_pending` is honored server-side.
function useQueueList(params: { offset: number; limit: number; ordering?: string; search?: string }) {
    const queries: Record<string, unknown> = { offset: params.offset, limit: params.limit, inspection_pending: "true" };
    if (params.ordering) queries.ordering = params.ordering;
    if (params.search) queries.search = params.search;
    return useListMaterialLots(queries);
}

export function ReceivingInspectionQueuePage() {
    const navigate = useNavigate();
    const [extendLot, setExtendLot] = useState<Lot | null>(null);
    return (
        <>
        <ModelEditorPage
            title="Receiving Inspection Queue"
            modelName="MaterialLots"
            useList={useQueueList}
            columns={[
                col({ header: "Lot #", renderCell: (l) => <span className="font-mono font-medium">{l.lot_number}</span> }),
                col({ header: "Material", renderCell: (l) => l.material_type_name ?? l.material_description ?? "—" }),
                col({ header: "Supplier", renderCell: (l) => l.supplier_name ?? "—" }),
                // One line: "300 EA" wrapped its unit under the number.
                col({ header: "Qty", renderCell: (l) => (
                    <span className="whitespace-nowrap tabular-nums">{`${l.quantity ?? "—"} ${l.unit_of_measure ?? ""}`.trim()}</span>
                ) }),
                col({
                    header: "Status",
                    renderCell: (l) => (
                        <div className="flex items-center gap-1.5">
                            {/* Words, as Incoming Inspection shows them: "Held", not QUARANTINE. */}
                            <StatusBadge status={l.status ?? ""}
                                label={l.status === "QUARANTINE" ? "Held" : enumLabel(l.status)} />
                            <LotHoldBadges lot={l} />
                        </div>
                    ),
                }),
            ]}
            renderActions={(l) => (
                // Right-aligned, the primary at one width: "Inspect" and "Review hold"
                // sat at ragged edges down the column.
                <div className="flex items-center justify-end gap-2">
                    {canExtend(l) && (
                        <Button size="sm" variant="outline" onClick={() => setExtendLot(l)}>
                            Extend shelf life
                        </Button>
                    )}
                    <Button
                        size="sm"
                        className="min-w-28"
                        onClick={() => navigate({ to: "/production/receiving-inspection/$lotId", params: { lotId: String(l.id) } })}
                    >
                        {/* One action per state, as on Materials: a held lot is reviewed. */}
                        {l.status === "QUARANTINE" ? "Review hold" : "Inspect"}
                    </Button>
                </div>
            )}
            showDetailsLink={false}
        />
        {extendLot && (
            <ExtendShelfLifeDialog
                lotId={String(extendLot.id)}
                lotNumber={extendLot.lot_number}
                currentExpiration={extendLot.expiration_date}
                open={extendLot !== null}
                onOpenChange={(o) => { if (!o) setExtendLot(null); }}
            />
        )}
        </>
    );
}
