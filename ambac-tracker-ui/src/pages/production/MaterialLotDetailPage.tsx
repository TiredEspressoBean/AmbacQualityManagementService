import { useState } from "react";
import { formatDate } from "@/lib/date-only";
import { Link, useNavigate, useParams } from "@tanstack/react-router";
import { queryOptions, useQuery } from "@tanstack/react-query";
import { ArrowLeft, ArrowRight, FileText, MapPin, Pencil, Tag } from "lucide-react";
import { api } from "@/lib/api/generated";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { EntityDocumentsEditor } from "@/components/documents/EntityDocumentsEditor";
import { LotHoldBadges } from "@/components/receiving/lotStatus";
import { LotHoldPanel } from "@/components/receiving/LotHoldPanel";
import { MoveLotDialog } from "@/components/locations/MoveLotDialog";
import { CorrectUsageLotDialog } from "@/components/receiving/CorrectUsageLotDialog";
import { ReasonActionButton } from "@/components/common/ReasonActionButton";
import { CorrectLotSourceDialog } from "@/components/receiving/CorrectLotSourceDialog";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { materialLotOptions } from "@/hooks/useReceivingMutations";
import { useReportEmail } from "@/hooks/useReportEmail";
import type { Schema } from "@/lib/api/types";

type Trace = Schema<"LotTrace">;
type TracePart = Schema<"TracePart">;

const traceOptions = (lotId: string) =>
    queryOptions({
        queryKey: ["material-lot", lotId, "trace"],
        queryFn: () => api.api_MaterialLots_trace_retrieve({ params: { id: lotId } }) as Promise<Trace>,
    });

const STATUS_LABEL: Record<string, string> = {
    ON_ORDER: "On order", RECEIVED: "Received", AWAITING_INSPECTION: "Awaiting inspection",
    ACCEPTED: "Accepted", REJECTED: "Rejected", IN_USE: "In use", CONSUMED: "Consumed",
    SCRAPPED: "Scrapped", QUARANTINE: "Held", RETURNED: "Returned", CANCELLED: "Cancelled", SHIPPED: "Shipped",
};

function Field({ label, children }: { label: string; children: React.ReactNode }) {
    return (
        <div className="min-w-0">
            <div className="text-xs text-muted-foreground">{label}</div>
            <div className="truncate text-sm">{children ?? "—"}</div>
        </div>
    );
}

function PartCell({ p }: { p: TracePart }) {
    return (
        <span>
            <span className="font-mono">{p.erp_id}</span>
            {p.part_type && <span className="text-muted-foreground"> · {p.part_type}</span>}
        </span>
    );
}

/**
 * One material lot: what it is, where it came from, where it went. The forward trace is
 * the recall question — every part this lot was drawn into, the assemblies those went
 * into, and the orders and customers they reached. It is only as complete as consumption
 * recording: a lot used without a step drawing from it leaves no trail.
 */
export function MaterialLotDetailPage() {
    const { lotId } = useParams({ strict: false }) as { lotId: string };
    const navigate = useNavigate();
    const { data: lot, isLoading } = useQuery(materialLotOptions(lotId));
    const [docsOpen, setDocsOpen] = useState(false);
    const [moveOpen, setMoveOpen] = useState(false);
    // A draw recorded against this lot that really came from another (leads, QA).
    const [wrongDraw, setWrongDraw] = useState<{ id: string; quantity: number } | null>(null);
    const [sourceOpen, setSourceOpen] = useState(false);
    const { has: hasPerm } = usePermissionSet();
    const { data: trace } = useQuery(traceOptions(lotId));
    const { downloadReport } = useReportEmail();

    if (isLoading || !lot) {
        return <div className="mx-auto max-w-5xl p-6"><div className="h-40 animate-pulse rounded bg-muted" /></div>;
    }
    const l = lot as Schema<"MaterialLot">;
    const unit = l.unit_of_measure ?? "";
    const b = trace?.backward;

    return (
        <div className="mx-auto max-w-5xl space-y-4 p-6">
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                    {/* A back link, as the other detail pages ("Materials / lot" read as a
                        half-breadcrumb). */}
                    <Link to="/production/material-lots"
                          className="mb-1 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                        <ArrowLeft className="mr-1 h-4 w-4" /> Material lots
                    </Link>
                    <h1 className="flex flex-wrap items-center gap-2 text-2xl font-semibold">
                        <span className="font-mono">{l.lot_number}</span>
                        <Badge variant="outline">{STATUS_LABEL[l.status ?? ""] ?? l.status}</Badge>
                        <LotHoldBadges lot={l} />
                    </h1>
                    <p className="text-sm text-muted-foreground">
                        {l.item_name || "—"}
                        {l.owner_name && (
                            <span className="ml-2 font-medium text-info">
                                Customer property — {l.owner_name}. Only their work may use it.
                            </span>
                        )}
                    </p>
                </div>
                <div className="flex flex-wrap gap-2">
                    {!l.holds_cores && (l.status === "AWAITING_INSPECTION" || l.status === "RECEIVED" || l.status === "QUARANTINE") && (
                        // Inspecting is the lot's next step; a hold is reviewed, and only a QA
                        // manager releases it, so it isn't the page's primary (walk 2026-12-02).
                        <Button size="sm" variant={l.status === "QUARANTINE" ? "outline" : "default"}
                                onClick={() => navigate({ to: "/production/receiving-inspection/$lotId", params: { lotId } })}>
                            {l.status === "QUARANTINE" ? "Review hold" : "Inspect"}
                        </Button>
                    )}
                    {/* The decided inspection stays reachable: its record, and Raise SCAR
                        on a rejected lot, live there. */}
                    {!l.holds_cores && (l.status === "ACCEPTED" || l.status === "REJECTED") && (
                        <Button size="sm" variant="outline"
                            onClick={() => navigate({ to: "/production/receiving-inspection/$lotId", params: { lotId } })}>
                            Inspection
                        </Button>
                    )}
                    {l.status !== "ON_ORDER" && (
                        <Button size="sm" variant="outline"
                            onClick={() => void downloadReport("material_lot_label", { lot_ids: [lotId], copies: 1, layout: "thermal" })}>
                            <Tag className="mr-1 h-4 w-4" /> Label
                        </Button>
                    )}
                    {/* The label carries no status; the removable tag does (ISO 9001 8.7.1). */}
                    {(l.status === "QUARANTINE" || l.status === "REJECTED") && (
                        <Button size="sm" variant="outline"
                            onClick={() => void downloadReport("hold_tag", { lot_id: lotId })}>
                            <Tag className="mr-1 h-4 w-4" /> Hold tag
                        </Button>
                    )}
                    {["RECEIVED", "AWAITING_INSPECTION", "ACCEPTED", "IN_USE", "QUARANTINE", "REJECTED"].includes(l.status ?? "") && (
                        <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setMoveOpen(true)}>
                            <MapPin className="mr-1 h-4 w-4" /> Move
                        </Button>
                    )}
                    {/* A suspect lot is held by hand; it's released through Review hold. */}
                    {/* Not on a lot of cores: its units are held one by one, and it has
                        no Review hold to release a lot-level hold from. */}
                    {hasPerm("hold_materiallot") && !l.holds_cores
                        && ["ACCEPTED", "IN_USE", "RECEIVED", "AWAITING_INSPECTION", "QUARANTINE"].includes(l.status ?? "")
                        && !(l.hold_reasons ?? []).includes("MANUAL") && (
                        <ReasonActionButton
                            label="Place hold" destructive variant="destructive"
                            title={`Hold ${l.lot_number}`}
                            description={<>Nothing can be drawn from it while it&rsquo;s held. It is released through{" "}
                                <strong>Review hold</strong>, with a reason, by someone who can decide holds; stock goes
                                back to what it was. Your reason is kept on the lot.</>}
                            placeholder="Why — e.g. supplier recall notice for this batch"
                            done={`${l.lot_number} is on hold.`}
                            run={(reason) => api.api_MaterialLots_place_hold_create({ reason }, { params: { id: lotId } })}
                        />
                    )}
                    <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setDocsOpen(true)}>
                        <FileText className="mr-1 h-4 w-4" /> Documents
                    </Button>
                    <Button size="sm" variant="outline"
                        onClick={() => void downloadReport("lot_trace", { lot_id: lotId })}>
                        <FileText className="mr-1 h-4 w-4" /> Trace (PDF)
                    </Button>
                    <Button size="sm" variant="outline"
                        onClick={() => void downloadReport("receiving_inspection_record", { lot_id: lotId })}>
                        <FileText className="mr-1 h-4 w-4" /> Inspection record
                    </Button>
                    {(l.awaiting_return || l.status === "RETURNED") && (
                        <Button size="sm" variant="outline"
                            onClick={() => void downloadReport("rtv_sheet", { lot_id: lotId })}>
                            RTV sheet
                        </Button>
                    )}
                </div>
            </div>

            <LotHoldPanel lot={l} />
            <EntityDocumentsEditor
                contentTypeModel="materiallot"
                objectId={String(l.id)}
                label={l.lot_number}
                description="Certificates and supplier paperwork. A lot split from a delivery shows the delivery's documents too."
                inheritedFrom={(l.lineage ?? []).map((a) => ({ objectId: a.id, label: `lot ${a.lot_number}` }))}
                open={docsOpen}
                onOpenChange={setDocsOpen}
            />

            <Card>
                <CardHeader className="pb-2"><CardTitle className="text-base">The lot</CardTitle></CardHeader>
                <CardContent className="grid grid-cols-2 gap-4 md:grid-cols-4">
                    {/* An expected receipt carries its expected quantity before anything has
                        arrived; nothing is on hand until it's received. */}
                    {l.status === "ON_ORDER" ? (
                        <Field label="On hand">{`0 ${unit}`} <span className="text-muted-foreground">· {l.quantity_remaining ?? l.quantity} expected</span></Field>
                    ) : (
                        <Field label="On hand">{`${l.quantity_remaining ?? "—"} ${unit}`} <span className="text-muted-foreground">of {l.quantity}</span></Field>
                    )}
                    {/* Every receipt records what was ordered; it's worth a line only when the
                        delivery differed from it (short or over). */}
                    {l.ordered_quantity != null && Number(l.ordered_quantity) !== Number(l.quantity) && (
                        <Field label="Ordered">{`${l.ordered_quantity} ${unit}`}{" "}
                            <span className="text-muted-foreground">{Number(l.quantity) > Number(l.ordered_quantity)
                                ? `· ${Number(l.quantity) - Number(l.ordered_quantity)} over`
                                : l.short_receipt === "BACKORDERED" ? "· rest back-ordered" : "· nothing more expected"}</span>
                            {/* The server's figure for what's still owed (the reopen's own rule): a
                                line re-released or delivered again owes what IT says, not
                                this delivery's ordered − received. Nothing owed, nothing to reopen. */}
                            {l.short_receipt === "CLOSED" && Number(l.still_owed ?? 0) <= 0 && (
                                <span className="text-muted-foreground"> · nothing left owed on the order</span>
                            )}
                            {l.short_receipt === "CLOSED" && Number(l.still_owed ?? 0) > 0 && hasPerm("change_materiallot") && (
                                <div className="pt-1">
                                    <ReasonActionButton
                                        label="Reopen the rest" variant="ghost"
                                        title={`Put the rest of ${l.lot_number}'s order back on order`}
                                        description={<>Marked &ldquo;that&rsquo;s all&rdquo;, but more is coming. The{" "}
                                            {Number(l.still_owed)} {unit} still owed goes back on
                                            order as an expected receipt — same PO, line and promised date. Your reason is kept on the lot.</>}
                                        placeholder="Why — e.g. the slip says the rest follows next week"
                                        done="The rest is back on order."
                                        run={(reason) => api.api_MaterialLots_reopen_remainder_create({ reason }, { params: { id: lotId } })}
                                    />
                                </div>
                            )}
                        </Field>
                    )}
                    <Field label="Counted as">{l.received_as_quantity && l.received_as_unit ? `${l.received_as_quantity} ${l.received_as_unit.toLowerCase()}` : null}</Field>
                    <Field label="Received">{l.received_date ? `${formatDate(l.received_date)}${l.received_by_name ? ` · ${l.received_by_name}` : ""}` : null}</Field>
                    <Field label="Location">{l.location
                        ? <Link to="/production/locations/$locationId" params={{ locationId: l.location }} className="underline">{l.location_path ?? l.storage_location}</Link>
                        : null}</Field>
                    {l.customer_shipment && (
                        <Field label="Shipped">
                            <Link to="/production/shipments/$shipmentId" params={{ shipmentId: String(l.customer_shipment) }} className="underline">{l.customer_shipment_number}</Link>
                        </Field>
                    )}
                    {l.erp_posted_at && (
                        <Field label="Posted to ERP">
                            {formatDate(l.erp_posted_at)}
                            {hasPerm("change_materiallot") && (
                                <div className="pt-1">
                                    <ReasonActionButton
                                        label="Unmark" variant="ghost"
                                        title={`${l.lot_number} wasn't posted to the ERP`}
                                        description={<>The &ldquo;posted&rdquo; mark comes off and the delivery returns to the next
                                            receipts sheet. The mark it had and your reason are kept on the lot.</>}
                                        placeholder="Why — e.g. ticked the wrong row; not keyed yet"
                                        done="Unmarked — it's back on the next receipts sheet."
                                        run={(reason) => api.api_Receipts_unmark_posted_create({ lot_id: lotId, reason })}
                                    />
                                </div>
                            )}
                        </Field>
                    )}
                    <Field label="Use by">{l.expiration_date ? formatDate(l.expiration_date) : null}</Field>
                    <Field label="CoC">{l.certificate_of_conformance
                        ? <a className="underline" href={l.certificate_of_conformance as string} target="_blank" rel="noreferrer">On file</a>
                        : null}</Field>
                </CardContent>
            </Card>

            <div className="grid gap-4 md:grid-cols-2">
                <Card>
                    {/* min-h-8 on both headers: the button made this one taller, and its
                        centred title sat ~4px below "Reached" beside it. */}
                    <CardHeader className="flex min-h-8 flex-row items-center justify-between pb-2">
                        <CardTitle className="text-base">Came from</CardTitle>
                        {/* Keyed wrong at receipt, and nothing taken from it yet. */}
                        {hasPerm("change_materiallot") && l.status !== "ON_ORDER"
                            && Number(l.quantity_remaining) === Number(l.quantity) && !l.child_lot_count && (
                            // Outline: a ghost button in the card header read as a bold heading.
                            <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setSourceOpen(true)}>
                                <Pencil className="mr-1 h-3.5 w-3.5" /> Correct receipt details
                            </Button>
                        )}
                    </CardHeader>
                    <CardContent className="grid grid-cols-2 gap-4">
                        <Field label="Supplier">{b?.supplier}</Field>
                        <Field label="Their lot">{b?.supplier_lot_number}</Field>
                        <Field label="Heat number">{b?.heat_number}</Field>
                        <Field label="Source">{b?.source_type}</Field>
                        <Field label="ERP PO / line">{b?.erp_po}</Field>
                        {l.replaces && (
                            <Field label="Replacement for">
                                <Link to="/production/material-lots/$lotId" params={{ lotId: String(l.replaces) }} className="font-mono underline">{l.replaces_lot_number}</Link>
                            </Field>
                        )}
                        {l.rma_number && <Field label="Supplier RMA">{l.rma_number}</Field>}
                        {(l.replacement_lots ?? []).length > 0 && (
                            <Field label="Replaced by">
                                {l.replacement_lots.map((r) => (
                                    <Link key={r.id} to="/production/material-lots/$lotId" params={{ lotId: r.id }} className="mr-2 font-mono underline">{r.lot_number}</Link>
                                ))}
                            </Field>
                        )}
                        <Field label="Split from">{b?.parent_lot_id
                            ? <Link to="/production/material-lots/$lotId" params={{ lotId: b.parent_lot_id }} className="font-mono underline">{b.parent_lot_number}</Link>
                            : null}</Field>
                        {(b?.split_lots.length ?? 0) > 0 && (
                            <div className="col-span-2">
                                <div className="text-xs text-muted-foreground">Split into</div>
                                <div className="flex flex-wrap gap-2 pt-1">
                                    {b!.split_lots.map((c) => (
                                        <Link key={c.lot_id} to="/production/material-lots/$lotId" params={{ lotId: c.lot_id }}>
                                            <Badge variant="outline" className="font-mono">
                                                {c.lot_number} · {c.quantity} · {STATUS_LABEL[c.status] ?? c.status}
                                            </Badge>
                                        </Link>
                                    ))}
                                </div>
                            </div>
                        )}
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="flex min-h-8 flex-row items-center pb-2"><CardTitle className="text-base">Reached</CardTitle></CardHeader>
                    <CardContent className="space-y-2 text-sm">
                        {(trace?.customers.length ?? 0) === 0 ? (
                            <p className="text-muted-foreground">No customer yet — nothing from this lot has reached an order or shipped.</p>
                        ) : (
                            <div className="flex flex-wrap gap-2">
                                {trace!.customers.map((c) => <Badge key={c}>{c}</Badge>)}
                            </div>
                        )}
                        <p className="text-xs text-muted-foreground">
                            Only what a step recorded drawing from this lot, or what shipped as a lot, appears here.
                        </p>
                    </CardContent>
                </Card>
            </div>

            <Card>
                <CardHeader className="pb-2"><CardTitle className="text-base">Where it went</CardTitle></CardHeader>
                <CardContent>
                    {(trace?.shipped.length ?? 0) > 0 && (
                        <div className="mb-3 space-y-1 text-sm">
                            {/* Shipped as a lot, not drawn into a part. */}
                            {trace!.shipped.map((sh) => (
                                <div key={sh.lot_id}>
                                    <span className="tabular-nums">{sh.quantity} {unit}</span>
                                    {sh.lot_number !== lot?.lot_number && <span className="text-muted-foreground"> from {sh.lot_number}</span>}
                                    {" shipped to "}{sh.customer}{" on "}
                                    <Link to="/production/shipments/$shipmentId" params={{ shipmentId: sh.shipment_id }} className="underline">
                                        {sh.shipment}
                                    </Link>
                                    <span className="text-muted-foreground"> · {formatDate(sh.shipped_at)}</span>
                                </div>
                            ))}
                        </div>
                    )}
                    {(trace?.forward.length ?? 0) === 0 ? (
                        (trace?.shipped.length ?? 0) === 0 && (
                            <p className="text-sm text-muted-foreground">Nothing has been drawn from this lot yet.</p>
                        )
                    ) : (
                        <div className="overflow-x-auto">
                            <table className="w-full text-sm">
                                <thead>
                                    <tr className="border-b text-left text-muted-foreground">
                                        <th className="py-2 pr-3 font-medium">Used</th>
                                        <th className="py-2 pr-3 font-medium">Part</th>
                                        <th className="py-2 pr-3 font-medium">Built into</th>
                                        <th className="py-2 pr-3 font-medium">Work order · order</th>
                                        <th className="py-2 font-medium">Customer</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {trace!.forward.map((u, i) => {
                                        const top = u.built_into.length ? u.built_into[u.built_into.length - 1] : u.part;
                                        return (
                                            <tr key={i} className="border-b align-top last:border-0">
                                                <td className="py-2 pr-3 tabular-nums">{u.quantity} {unit}<div className="text-xs text-muted-foreground">{u.step ?? ""}</div>
                                                    {/* Drawn from a lot split off this one. */}
                                                    {u.lot_number !== lot?.lot_number && <div className="text-xs text-muted-foreground">from {u.lot_number}</div>}
                                                    {u.usage_id && u.lot_number === l.lot_number && hasPerm("apply_cyclecount") && (
                                                        <button type="button" className="text-xs text-muted-foreground underline hover:text-foreground"
                                                            onClick={() => u.usage_id && setWrongDraw({ id: u.usage_id, quantity: u.quantity })}>
                                                            Wrong lot?
                                                        </button>
                                                    )}</td>
                                                <td className="py-2 pr-3">{u.part ? <PartCell p={u.part} /> : "—"}</td>
                                                <td className="py-2 pr-3">
                                                    {u.built_into.length === 0 ? <span className="text-muted-foreground">—</span>
                                                        : u.built_into.map((a, j) => (
                                                            <span key={a.part_id} className="inline-flex items-center gap-1">
                                                                {j > 0 && <ArrowRight className="h-3 w-3 text-muted-foreground" />}
                                                                <PartCell p={a} />
                                                            </span>
                                                        ))}
                                                </td>
                                                <td className="py-2 pr-3">{[top?.work_order, top?.order].filter(Boolean).join(" · ") || "—"}</td>
                                                <td className="py-2">
                                                    {top?.customer ?? "—"}
                                                    {top?.shipment_id ? (
                                                        <div className="text-xs">
                                                            <Link to="/production/shipments/$shipmentId" params={{ shipmentId: top.shipment_id }} className="underline">
                                                                Shipped {top.shipment}
                                                            </Link>
                                                            {top.shipped_at ? ` · ${formatDate(top.shipped_at)}` : ""}
                                                        </div>
                                                    ) : top ? <div className="text-xs text-muted-foreground">Not shipped</div> : null}
                                                </td>
                                            </tr>
                                        );
                                    })}
                                </tbody>
                            </table>
                        </div>
                    )}
                </CardContent>
            </Card>

            <MoveLotDialog lot={{ id: lotId, lot_number: l.lot_number, storage_location: l.storage_location,
                                  quantity_remaining: l.quantity_remaining, unit_of_measure: l.unit_of_measure }}
                open={moveOpen} onOpenChange={setMoveOpen} />
            {sourceOpen && (
                <CorrectLotSourceDialog open onOpenChange={setSourceOpen}
                    lot={{ id: lotId, lot_number: l.lot_number,
                           supplier: l.supplier ? String(l.supplier) : null,
                           material: l.material ? String(l.material) : null,
                           material_type: l.material_type ? String(l.material_type) : null,
                           erp_po_number: l.erp_po_number, erp_po_line: l.erp_po_line,
                           erp_po_release: l.erp_po_release }} />
            )}
            {wrongDraw && (
                <CorrectUsageLotDialog usageId={wrongDraw.id} lotId={lotId} lotNumber={l.lot_number}
                    quantity={wrongDraw.quantity} unitOfMeasure={l.unit_of_measure}
                    materialId={l.material ? String(l.material) : null}
                    materialTypeId={l.material_type ? String(l.material_type) : null}
                    open onOpenChange={(o) => { if (!o) setWrongDraw(null); }} />
            )}
            <RecordHistoryCard endpoint="MaterialLots" id={lotId} model="materiallot" />
        </div>
    );
}
