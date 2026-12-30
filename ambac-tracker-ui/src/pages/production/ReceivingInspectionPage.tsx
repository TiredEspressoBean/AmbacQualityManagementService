import { useMemo, useRef, useState } from "react";
import { ConfirmButton } from "@/components/common/ConfirmButton";
import { LoadFailed } from "@/components/common/LoadFailed";
import { isForbidden } from "@/lib/api/describeApiError";
import { recordedDefectReason, withRecordedDefects } from "@/lib/receiving-tally";
import { Link, useParams, useNavigate } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { StatusBadge } from "@/components/ui/status-badge";
import { enumLabel } from "@/lib/date-only";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import type { Schema } from "@/lib/api/types";
import {
    useSamplePlan, useOpenInspection, useRecordUnits, useRecordBulk, useAcceptLot, useAcceptIncomplete, useRejectLot, useRaiseScar,
    useUploadLotCoC, materialLotOptions } from "@/hooks/useReceivingMutations";
import { useSupplierQualificationStatus } from "@/hooks/useSupplierQualifications";
import { EntityDocumentsEditor } from "@/components/documents/EntityDocumentsEditor";
import { RejectDispositionDialog, rejectOutcomeMessage, type RejectDispositionValues } from "@/components/reject-disposition-dialog";
import { ExtendShelfLifeDialog } from "@/components/receiving/ExtendShelfLifeDialog";
import { LotHoldBadges, canExtend, lotHolds } from "@/components/receiving/lotStatus";
import { LotHoldPanel } from "@/components/receiving/LotHoldPanel";
import { ReportButton } from "@/components/reports/ReportButton";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { ApprovalSignaturePanel } from "@/components/approval/ApprovalSignaturePanel";
import { ArrowLeft, FileText } from "lucide-react";

type Char = NonNullable<Schema<"SamplePlanResponse">["characteristics"]>[number];

/** Warns when the lot's supplier isn't qualified for its part type. */
function QualificationBanner({ supplierId, partTypeId, held }: {
    supplierId?: string | null; partTypeId?: string | null; held: boolean;
}) {
    const { data: q, error } = useSupplierQualificationStatus(supplierId ?? undefined, partTypeId ?? undefined);
    // A refused or failed check showed nothing, which read as "qualified": an unqualified
    // lot that isn't held lost its only warning.
    if (supplierId && error) {
        return (
            <div className="rounded-md border border-dashed p-3 text-sm text-muted-foreground">
                {isForbidden(error)
                    ? "Couldn't check supplier qualification: you don't have access to it."
                    : "Couldn't check supplier qualification."}
            </div>
        );
    }
    if (!supplierId || !q || q.qualified) return null;
    return (
        <div className="rounded-md border border-warning/40 bg-warning/10 p-3 text-sm">
            This lot's supplier is <b>not qualified</b> for this item.{" "}
            {held
                ? "The lot is held for it until a quality manager releases the hold or the supplier is qualified under Approved Suppliers."
                : "The lot isn't held for it."}
        </div>
    );
}

/** Dedicated Certificate of Conformance capture — populates the lot's
 *  `certificate_of_conformance` FileField (what the supplier scorecard's
 *  CoC-compliance metric reads), distinct from generic attached Documents. */
function CocCapture({ lotId, cocUrl, required }: { lotId: string; cocUrl?: string | null; required: boolean }) {
    const upload = useUploadLotCoC();
    const inputRef = useRef<HTMLInputElement>(null);
    const pick = () => inputRef.current?.click();
    const onFile = (e: React.ChangeEvent<HTMLInputElement>) => {
        const f = e.target.files?.[0];
        if (f) upload.mutate({ id: lotId, file: f }, {
            onSuccess: () => toast.success("Certificate of Conformance saved"),
            onError: () => toast.error("Could not upload the certificate"),
        });
        e.target.value = "";
    };
    return (
        <div className="rounded-md border p-3 flex items-center gap-2 text-sm">
            <FileText className="h-4 w-4 text-muted-foreground shrink-0" />
            {cocUrl ? (
                <>
                    <span>Certificate of Conformance on file.</span>
                    <a href={cocUrl} target="_blank" rel="noreferrer" className="link">View</a>
                </>
            ) : (
                // A warning only where the item requires a CoC; elsewhere it's just absent.
                <span className={required ? "text-warning" : "text-muted-foreground"}>
                    {required ? "No Certificate of Conformance captured — this item requires one." : "No Certificate of Conformance on file."}
                </span>
            )}
            <input ref={inputRef} type="file" accept="image/*,application/pdf" capture="environment" className="hidden" onChange={onFile} />
            <Button variant="outline" size="sm" className="ml-auto" disabled={upload.isPending} onClick={pick}>
                {upload.isPending ? "Uploading…" : cocUrl ? "Replace" : "Upload CoC"}
            </Button>
        </div>
    );
}

/** null = not yet entered; true/false = within / out of spec. */
function cellInSpec(c: Char, raw: string | undefined): boolean | null {
    if (raw === undefined || raw === "") return null;
    if (c.type === "PASS_FAIL") return raw === "PASS";
    const v = parseFloat(raw);
    if (Number.isNaN(v)) return null;
    if (c.nominal == null || c.upper_tol == null || c.lower_tol == null) return true; // no tolerance to judge against
    return v >= c.nominal - c.lower_tol && v <= c.nominal + c.upper_tol;
}

export function ReceivingInspectionPage() {
    const { lotId } = useParams({ strict: false }) as { lotId: string };
    const navigate = useNavigate();

    const lotQuery = useQuery(materialLotOptions(lotId));
    const lot = lotQuery.data;

    const { data: samplePlan, isError: noPlan } = useSamplePlan(lotId);
    const characteristics = (samplePlan?.characteristics ?? []) as Char[];
    const n = samplePlan?.sample_size ?? 0;
    const ac = samplePlan?.accept_number ?? 0;
    const re = samplePlan?.reject_number ?? 1;

    // Z1.9 variables plan: measures one characteristic, accepts on x̄/s vs k (no Ac/Re).
    const isVariables = samplePlan?.method === "K_SINGLE" || samplePlan?.k != null;
    const varChar = isVariables
        ? characteristics.find((c) => String(c.id) === String(samplePlan?.variables_characteristic_id))
        : undefined;

    // Industry-standard receiving default = attribute "count defectives" over the
    // sample (matches C=0 / Z1.4). Variables always measures per unit; otherwise switch
    // to per-unit capture only when the plan has numeric characteristics. User can override.
    const [modeOverride, setModeOverride] = useState<"unit" | "bulk" | null>(null);
    const hasNumericChar = characteristics.some((c) => c.type === "NUMERIC");
    const mode: "unit" | "bulk" = isVariables ? "unit" : (modeOverride ?? (hasNumericChar ? "unit" : "bulk"));
    const [bulkDefectives, setBulkDefectives] = useState("0");
    const [docsOpen, setDocsOpen] = useState(false);
    const [extendOpen, setExtendOpen] = useState(false);
    const [rejectOpen, setRejectOpen] = useState(false);
    const [rejectSubmitting, setRejectSubmitting] = useState(false);
    // cells keyed `${unit}:${charId}`
    const [cells, setCells] = useState<Record<string, string>>({});
    const setCell = (unit: number, charId: string, v: string) =>
        setCells((prev) => ({ ...prev, [`${unit}:${charId}`]: v }));

    const openMut = useOpenInspection();
    const recordMut = useRecordUnits();
    const recordBulkMut = useRecordBulk();
    const acceptMut = useAcceptLot();
    const acceptIncompleteMut = useAcceptIncomplete();
    const [incompleteOpen, setIncompleteOpen] = useState(false);
    const [incompleteReason, setIncompleteReason] = useState("");
    // The sample is unfinished until the server has a verdict: Accept then takes a
    // reason and an approval (a holder of accept_incomplete_sample approves their own).
    const sampleUnfinished = samplePlan?.report_status === "PENDING";
    const acceptWaiting = samplePlan?.accept_incomplete_pending ?? null;
    const canAcceptIncomplete = usePermissionSet().has("accept_incomplete_sample");
    // Accepting or rejecting a lot is its own perm (inspect_materiallot; ruling 2026-12-01).
    const canInspect = usePermissionSet().has("inspect_materiallot");
    const rejectMut = useRejectLot();
    const scarMut = useRaiseScar();
    // A SCAR is a supplier-tagged CAPA; raise_scar is gated by initiate_capa
    // server-side (MaterialLotViewSet.action_permissions).
    const canInitiateCapa = usePermissionSet().has("initiate_capa");
    // Rejecting a whole lot back to the vendor is its own permission; without it the
    // dialog sends a request to QA instead.
    const canRejectWholeLot = usePermissionSet().has("reject_whole_lot");

    const units = useMemo(() => Array.from({ length: n }, (_, i) => i + 1), [n]);

    const unitDefective = (u: number) =>
        characteristics.some((c) => cellInSpec(c, cells[`${u}:${c.id}`]) === false);
    const unitComplete = (u: number) =>
        characteristics.length > 0 && characteristics.every((c) => cellInSpec(c, cells[`${u}:${c.id}`]) !== null);

    const recordedDefects = samplePlan?.recorded_defects ?? [];
    const readingDefectives = units.filter(unitDefective).length;
    const defectives = withRecordedDefects(readingDefectives, recordedDefects);
    const unitsComplete = units.filter(unitComplete).length;
    const verdict: "reject" | "accept" | "progress" =
        defectives >= re ? "reject" : unitsComplete >= n && defectives <= ac ? "accept" : "progress";

    // Z1.9 variables verdict — advisory; the backend evaluate_lot_acceptance is
    // authoritative when measurements are recorded. Computes x̄/s and the quality
    // index against k from the variables characteristic's tolerances.
    const variablesVerdict = useMemo(() => {
        if (!isVariables || !varChar || samplePlan?.k == null) return null;
        const vals = units.map((u) => parseFloat(cells[`${u}:${varChar.id}`])).filter((v) => !Number.isNaN(v));
        if (vals.length < Math.max(n, 2)) return { state: "progress" as const, recorded: vals.length };
        const mean = vals.reduce((a, b) => a + b, 0) / vals.length;
        const s = Math.sqrt(vals.reduce((a, b) => a + (b - mean) ** 2, 0) / (vals.length - 1));
        const usl = varChar.nominal != null && varChar.upper_tol != null ? varChar.nominal + varChar.upper_tol : null;
        const lsl = varChar.nominal != null && varChar.lower_tol != null ? varChar.nominal - varChar.lower_tol : null;
        const k = samplePlan.k as number;
        const qu = usl != null && s > 0 ? (usl - mean) / s : null;
        const ql = lsl != null && s > 0 ? (mean - lsl) / s : null;
        const idx = [qu, ql].filter((q): q is number => q != null);
        const accept = s === 0
            ? (usl == null || mean <= usl) && (lsl == null || mean >= lsl)
            : idx.length > 0 && idx.every((q) => q >= k);
        return { state: accept ? ("accept" as const) : ("reject" as const), mean, s, qu, ql, k, recorded: vals.length };
    }, [isVariables, varChar, samplePlan, units, cells, n]);

    if (lotQuery.isLoading) return <div className="p-6">Loading…</div>;
    if (!lot) return <LoadFailed what="lot" error={lotQuery.error} onRetry={() => void lotQuery.refetch()} />;

    function buildUnitsPayload() {
        return units
            .map((u) => ({
                sample_number: u,
                measurements: characteristics
                    .map((c) => {
                        const raw = cells[`${u}:${c.id}`];
                        if (raw === undefined || raw === "") return null;
                        return c.type === "PASS_FAIL"
                            ? { definition: String(c.id), value_pass_fail: raw as "PASS" | "FAIL" }
                            : { definition: String(c.id), value_numeric: parseFloat(raw) };
                    })
                    .filter(Boolean) as { definition: string; value_numeric?: number; value_pass_fail?: "PASS" | "FAIL" }[],
            }))
            .filter((u) => u.measurements.length > 0);
    }

    // Reject = open a nonconformance, not just a status flip. Reject the lot, then
    // open a QuarantineDisposition linked to the lot's inspection report (which
    // carries material_lot); optionally raise a SCAR for return-to-supplier. The
    // direct QuarantineDisposition.material_lot FK is the small backend follow-up
    // (design §10.7) — today we link via the report so the flow is real end-to-end.
    async function confirmReject(values: RejectDispositionValues) {
        if (!lot) return;
        setRejectSubmitting(true);
        try {
            // One call: the server rejects (all, or the bad pieces split off) and opens the
            // disposition with it — no second request to fail half-way.
            const res = await rejectMut.mutateAsync({
                id: lotId,
                disposition_type: values.disposition_type,
                severity: values.severity,
                description: values.description,
                rejected_quantity: values.rejected_quantity,
                whole_lot: values.whole_lot,
                // The server raises it with the reject — or, on a whole-lot request, when
                // QA confirms it (none if declined).
                raise_scar: values.raise_scar && !!lot.supplier,
            });
            toast.success(rejectOutcomeMessage(res));
            navigate({ to: "/production/material-lots" });
        } catch {
            toast.error("Could not reject lot");
        } finally {
            setRejectSubmitting(false);
            setRejectOpen(false);
        }
    }

    return (
        <div className="container mx-auto max-w-4xl space-y-4 p-6">
            <Link to="/production/material-lots" search={{ tab: "awaiting" }}
                className="inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                <ArrowLeft className="mr-1 h-4 w-4" /> Awaiting inspection
            </Link>
            <h1 className="text-2xl font-bold">Receiving inspection</h1>
            <Card>
                <CardHeader>
                    <CardTitle className="flex items-center gap-3">
                        <Link to="/production/material-lots/$lotId" params={{ lotId: lot.id }} className="font-mono hover:underline" title="Open the lot record">
                            {lot.lot_number}
                        </Link>
                        <StatusBadge status={lot.status} label={lot.status === "QUARANTINE" ? "Held" : enumLabel(lot.status)} />
                        <LotHoldBadges lot={lot} />
                        <div className="ml-auto flex items-center gap-2">
                            {canExtend(lot) && (
                                <Button aria-haspopup="dialog" variant="outline" size="sm" onClick={() => setExtendOpen(true)}>
                                    Extend shelf life
                                </Button>
                            )}
                            <Button aria-haspopup="dialog" variant="outline" size="sm" onClick={() => setDocsOpen(true)}>
                                <FileText className="h-4 w-4 mr-1" /> Documents
                            </Button>
                            <ReportButton reportType="receiving_inspection_record" params={{ lot_id: lotId }}
                                label="Inspection record" size="sm" variant="outline" allowEmail />
                        </div>
                    </CardTitle>
                    <p className="text-sm text-muted-foreground">
                        {lot.item_name || lot.material_description || "—"} · {lot.supplier_name ?? "no supplier"} · qty {lot.quantity}
                        {lot.heat_number ? ` · heat ${lot.heat_number}` : ""}
                    </p>
                </CardHeader>
                <CardContent className="space-y-3">
                    <LotHoldPanel lot={lot} />
                    <QualificationBanner supplierId={lot.supplier as string | null} partTypeId={lot.material_type as string | null}
                        held={lotHolds(lot).includes("SUPPLIER_UNQUALIFIED")} />
                    <CocCapture lotId={lotId} cocUrl={lot.certificate_of_conformance as string | null} required={!!lot.item_requires_coc} />
                    {noPlan && (
                        <p className="text-sm text-destructive">
                            No receiving inspection plan for this item. Create one under Supply → Receiving
                            Inspection Plans, then open the inspection.
                        </p>
                    )}
                    {samplePlan && (
                        <div className="rounded-md border p-3 text-sm">
                            <div className="font-medium">
                                {/* Blank labels: the inspection's frozen plan is no longer the rule's. */}
                                Sample plan{samplePlan.strategy
                                    ? ` (${enumLabel(samplePlan.strategy)}, level ${samplePlan.inspection_level}${samplePlan.severity ? `, ${enumLabel(samplePlan.severity).toLowerCase()}` : ""})`
                                    : " (as set when the inspection opened)"}
                            </div>
                            <div className="text-muted-foreground">
                                {isVariables ? (
                                    <>Inspect <b>{n}</b> of {lot.quantity} · measure <b>{varChar?.label ?? "characteristic"}</b> · accept if x̄/s index ≥ k = <b>{samplePlan.k}</b></>
                                ) : (
                                    <>Inspect <b>{n}</b> of {lot.quantity} · Accept ≤ <b>{ac}</b> · Reject ≥ <b>{re}</b></>
                                )}
                            </div>
                        </div>
                    )}

                    {/* Inspecting a lot — opening it, its readings, its verdict — is the
                        inspector's (inspect_materiallot; ruling 2026-12-30). */}
                    {!canInspect && ["RECEIVED", "AWAITING_INSPECTION"].includes(lot.status ?? "") && !samplePlan?.has_substeps && (
                        <p className="text-sm text-muted-foreground">An inspector records this lot's inspection.</p>
                    )}
                    {canInspect && lot.status === "RECEIVED" && (
                        <Button disabled={noPlan || openMut.isPending}
                            onClick={() => openMut.mutate({ id: lotId }, {
                                onSuccess: () => { toast.success("Inspection opened"); lotQuery.refetch(); },
                                onError: () => toast.error("Could not open inspection"),
                            })}>
                            {openMut.isPending ? "Opening…" : "Open Inspection"}
                        </Button>
                    )}

                    {lot.status === "AWAITING_INSPECTION" && samplePlan?.has_substeps && (
                        <DwiLaunch samplePlan={samplePlan} lotId={lotId} navigate={navigate} />
                    )}
                    {/* The run decides the lot when its sample is done; accepting it before
                        then takes a reason and an approval, from here. */}
                    {canInspect && lot.status === "AWAITING_INSPECTION" && samplePlan?.has_substeps && sampleUnfinished && (
                        <div className="border-t pt-3 space-y-2">
                            {acceptWaiting ? (
                                <p className="text-sm text-muted-foreground">
                                    Waiting for approval to accept with the sample unfinished ({acceptWaiting}).
                                </p>
                            ) : (
                                <Button aria-haspopup="dialog" variant="outline" size="sm" onClick={() => setIncompleteOpen(true)}>
                                    Accept unfinished…
                                </Button>
                            )}
                        </div>
                    )}

                    {canInspect && lot.status === "AWAITING_INSPECTION" && !samplePlan?.has_substeps && (
                        <div className="space-y-3">
                            {!isVariables && (
                                <div className="flex gap-1">
                                    <Button size="sm" variant={mode === "bulk" ? "default" : "outline"}
                                        onClick={() => setModeOverride("bulk")}>Count defectives</Button>
                                    <Button size="sm" variant={mode === "unit" ? "default" : "outline"}
                                        onClick={() => setModeOverride("unit")} disabled={characteristics.length === 0}>Measure each unit</Button>
                                </div>
                            )}

                            {mode === "unit" && characteristics.length === 0 && (
                                <p className="text-sm text-muted-foreground">No characteristics on the receiving step — use Bulk, or accept/reject below.</p>
                            )}

                            {mode === "unit" && characteristics.length > 0 && (
                                <>
                                    <div className="overflow-x-auto">
                                        <Table>
                                            <TableHeader>
                                                <TableRow>
                                                    <TableHead className="w-16">Unit</TableHead>
                                                    {characteristics.map((c) => (
                                                        <TableHead key={c.id}>
                                                            {c.label}
                                                            {c.type === "NUMERIC" && c.nominal != null && (
                                                                <span className="ml-1 text-xs font-normal text-muted-foreground">
                                                                    {c.nominal}
                                                                    {c.upper_tol != null && ` +${c.upper_tol}`}
                                                                    {c.lower_tol != null && ` −${c.lower_tol}`}
                                                                    {c.unit ? ` ${c.unit}` : ""}
                                                                </span>
                                                            )}
                                                        </TableHead>
                                                    ))}
                                                    <TableHead className="w-20">Unit</TableHead>
                                                </TableRow>
                                            </TableHeader>
                                            <TableBody>
                                                {units.map((u) => {
                                                    const def = unitDefective(u);
                                                    return (
                                                        <TableRow key={u} className={def ? "bg-destructive/10" : ""}>
                                                            <TableCell className="font-medium tabular-nums">{u}</TableCell>
                                                            {characteristics.map((c) => {
                                                                const key = `${u}:${c.id}`;
                                                                const spec = cellInSpec(c, cells[key]);
                                                                const bad = spec === false;
                                                                return (
                                                                    <TableCell key={c.id}>
                                                                        {c.type === "PASS_FAIL" ? (
                                                                            <Select value={cells[key] ?? ""} onValueChange={(v) => setCell(u, String(c.id), v)}>
                                                                                <SelectTrigger className={`w-24 ${bad ? "border-destructive text-destructive" : ""}`}><SelectValue placeholder="—" /></SelectTrigger>
                                                                                <SelectContent>
                                                                                    <SelectItem value="PASS">Pass</SelectItem>
                                                                                    <SelectItem value="FAIL">Fail</SelectItem>
                                                                                </SelectContent>
                                                                            </Select>
                                                                        ) : (
                                                                            <Input className={`w-28 ${bad ? "border-destructive text-destructive" : ""}`}
                                                                                value={cells[key] ?? ""} placeholder={c.unit || "value"}
                                                                                onChange={(e) => setCell(u, String(c.id), e.target.value)} />
                                                                        )}
                                                                    </TableCell>
                                                                );
                                                            })}
                                                            <TableCell>
                                                                {def ? <Badge variant="destructive">Defect</Badge>
                                                                    : unitComplete(u) ? <Badge variant="outline" className="border-success text-success">OK</Badge>
                                                                        : <span className="text-xs text-muted-foreground">—</span>}
                                                            </TableCell>
                                                        </TableRow>
                                                    );
                                                })}
                                            </TableBody>
                                        </Table>
                                    </div>
                                    {isVariables ? (
                                        <TooltipProvider>
                                            <Tooltip>
                                                <TooltipTrigger asChild>
                                                    <div className="inline-flex items-center gap-2 text-sm font-medium cursor-default">
                                                        Variables verdict:
                                                        {variablesVerdict?.state === "accept" ? (
                                                            <Badge className="bg-success text-success-foreground hover:bg-success">Accept</Badge>
                                                        ) : variablesVerdict?.state === "reject" ? (
                                                            <Badge variant="destructive">Reject</Badge>
                                                        ) : (
                                                            <span className="text-muted-foreground">{variablesVerdict?.recorded ?? 0}/{n} readings</span>
                                                        )}
                                                    </div>
                                                </TooltipTrigger>
                                                <TooltipContent>
                                                    {variablesVerdict && variablesVerdict.state !== "progress" ? (
                                                        <div className="text-xs space-y-0.5">
                                                            <div>x̄ = {variablesVerdict.mean.toFixed(4)} · s = {variablesVerdict.s.toFixed(4)}</div>
                                                            {variablesVerdict.qu != null && <div>QU = (USL−x̄)/s = {variablesVerdict.qu.toFixed(3)}</div>}
                                                            {variablesVerdict.ql != null && <div>QL = (x̄−LSL)/s = {variablesVerdict.ql.toFixed(3)}</div>}
                                                            <div>k = {variablesVerdict.k.toFixed(3)} · accept if index ≥ k</div>
                                                        </div>
                                                    ) : (
                                                        <div className="text-xs">Enter all {n} sampled readings of {varChar?.label} to compute the verdict.</div>
                                                    )}
                                                </TooltipContent>
                                            </Tooltip>
                                        </TooltipProvider>
                                    ) : (
                                        <div className={`text-sm font-medium ${verdict === "reject" ? "text-destructive" : verdict === "accept" ? "text-success" : "text-muted-foreground"}`}>
                                            Defectives: {defectives}{recordedDefectReason(readingDefectives, recordedDefects)} / Accept ≤ {ac} / Reject ≥ {re}
                                            {verdict === "reject" && " — will REJECT"}
                                            {verdict === "accept" && " — will ACCEPT"}
                                            {verdict === "progress" && ` — ${unitsComplete}/${n} units inspected`}
                                        </div>
                                    )}
                                    <Button variant="outline" disabled={recordMut.isPending}
                                        onClick={() => recordMut.mutate({ id: lotId, units: buildUnitsPayload() }, {
                                            onSuccess: () => { toast.success("Measurements recorded"); lotQuery.refetch(); },
                                            onError: () => toast.error("Could not record measurements"),
                                        })}>
                                        Record Measurements
                                    </Button>
                                </>
                            )}

                            {mode === "bulk" && (() => {
                                const typed = parseInt(bulkDefectives) || 0;
                                const bd = withRecordedDefects(typed, recordedDefects);
                                const v = bd >= re ? "reject" : bd <= ac ? "accept" : "progress";
                                return (
                                    <div className="space-y-2">
                                        <p className="text-sm text-muted-foreground">
                                            Inspect the sample of {n} and record the number of defectives found.
                                        </p>
                                        <div className="flex items-center gap-2">
                                            <span className="text-sm">Defectives found</span>
                                            <Input className="w-24" type="number" min={0} value={bulkDefectives}
                                                onChange={(e) => setBulkDefectives(e.target.value)} />
                                            <span className="text-sm text-muted-foreground">of {n} inspected</span>
                                        </div>
                                        <div className={`text-sm font-medium ${v === "reject" ? "text-destructive" : v === "accept" ? "text-success" : "text-muted-foreground"}`}>
                                            Defectives: {bd}{recordedDefectReason(typed, recordedDefects)} / Accept ≤ {ac} / Reject ≥ {re}
                                            {v === "reject" && " — will REJECT"}
                                            {v === "accept" && " — will ACCEPT"}
                                        </div>
                                        <Button variant="outline" disabled={recordBulkMut.isPending}
                                            onClick={() => recordBulkMut.mutate({ id: lotId, defectives_found: typed }, {
                                                onSuccess: () => { toast.success("Result recorded"); lotQuery.refetch(); },
                                                onError: () => toast.error("Could not record result"),
                                            })}>
                                            Record Result
                                        </Button>
                                    </div>
                                );
                            })()}

                            {acceptWaiting && (
                                <p className="text-sm text-muted-foreground border-t pt-3">
                                    Waiting for approval to accept with the sample unfinished ({acceptWaiting}).
                                    Finishing the sample decides the lot instead.
                                </p>
                            )}
                            {canInspect ? (
                            <div className="flex gap-2 border-t pt-3">
                                <Button disabled={acceptMut.isPending || !!acceptWaiting}
                                    onClick={() => sampleUnfinished
                                        ? setIncompleteOpen(true)
                                        : acceptMut.mutate({ id: lotId }, {
                                            onSuccess: () => { toast.success("Lot accepted"); navigate({ to: "/production/material-lots" }); },
                                            onError: () => toast.error("Could not accept lot"),
                                        })}>
                                    {sampleUnfinished ? "Accept unfinished…" : "Accept"}
                                </Button>
                                <Button variant="destructive" disabled={rejectMut.isPending || rejectSubmitting}
                                    onClick={() => setRejectOpen(true)}>
                                    Reject
                                </Button>
                            </div>
                            ) : (
                                <p className="border-t pt-3 text-sm text-muted-foreground">
                                    Accepting or rejecting the lot is for incoming inspectors.
                                </p>
                            )}
                        </div>
                    )}

                    {(lot.status === "ACCEPTED" || lot.status === "REJECTED") && (
                        <div className="space-y-3">
                            <p className="text-sm">This lot has been <b>{enumLabel(lot.status).toLowerCase()}</b>.</p>
                            {lot.status === "REJECTED" && lot.supplier && canInitiateCapa && (
                                <ConfirmButton disabled={scarMut.isPending}
                                    title={`Raise a SCAR with ${lot.supplier_name ?? "the supplier"}?`}
                                    description="A supplier corrective action request is opened against this rejected lot, for the supplier to answer."
                                    confirmLabel="Raise SCAR"
                                    onConfirm={() => scarMut.mutate({ id: lotId }, {
                                        onSuccess: (r: { capa_number?: string; already_open?: boolean }) =>
                                            r?.already_open
                                                ? toast.info(`A SCAR is already open on this lot (${r.capa_number})`)
                                                : toast.success(`SCAR raised${r?.capa_number ? ` (${r.capa_number})` : ""}`),
                                        onError: () => toast.error("Could not raise SCAR"),
                                    })}>
                                    Raise SCAR…
                                </ConfirmButton>
                            )}
                        </div>
                    )}
                </CardContent>
            </Card>
            {/* A request to accept with the sample unfinished: approved here (signature +
                password), and kept here as the record once decided. */}
            {samplePlan?.report_id && (
                <ApprovalSignaturePanel
                    contentTypeModel="qualityreports"
                    objectId={String(samplePlan.report_id)}
                    contentTitle={lot.lot_number ?? String(lot.id)}
                    contentKind="Accept lot with the sample unfinished"
                    title="Accept with the sample unfinished"
                    description="The sampling plan reached no verdict; accepting the lot takes an approved reason."
                />
            )}
            <EntityDocumentsEditor
                contentTypeModel="materiallot"
                objectId={String(lot.id)}
                label={lot.lot_number}
                description="Certificate of Conformance, mill/material certs, packing slips, and supplier documents for this lot."
                inheritedFrom={(lot.lineage ?? []).map((a) => ({ objectId: a.id, label: `lot ${a.lot_number}` }))}
                open={docsOpen}
                onOpenChange={setDocsOpen}
            />
            <RejectDispositionDialog
                open={rejectOpen}
                onOpenChange={setRejectOpen}
                lotNumber={lot.lot_number ?? String(lot.id)}
                supplierName={lot.supplier_name}
                hasSupplier={!!lot.supplier}
                canRaiseScar={canInitiateCapa}
                quantity={Number(lot.quantity ?? 0)}
                defectives={mode === "bulk" ? withRecordedDefects(parseInt(bulkDefectives) || 0, recordedDefects) : defectives}
                defectivesReason={recordedDefectReason(mode === "bulk" ? (parseInt(bulkDefectives) || 0) : readingDefectives, recordedDefects)}
                sampleSize={n}
                acceptNumber={ac}
                submitting={rejectSubmitting}
                onConfirm={confirmReject}
                canRejectWholeLot={canRejectWholeLot}
                unitOfMeasure={lot.unit_of_measure}
            />
            <Dialog open={incompleteOpen} onOpenChange={setIncompleteOpen}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>Accept with the sample unfinished</DialogTitle>
                        <DialogDescription>
                            The sampling plan hasn't reached a verdict. The lot can be accepted on a reason
                            that is approved — the record shows it was accepted unfinished, not passed.
                            {canAcceptIncomplete
                                ? " You hold that authority, so your reason approves it now."
                                : " It waits for someone who may approve it (QA)."}
                        </DialogDescription>
                    </DialogHeader>
                    <Textarea value={incompleteReason} onChange={(e) => setIncompleteReason(e.target.value)}
                        placeholder="Why accept it before the sample is finished?" rows={3} />
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setIncompleteOpen(false)}>Cancel</Button>
                        <Button disabled={incompleteReason.trim().length < 10 || acceptIncompleteMut.isPending}
                            onClick={() => acceptIncompleteMut.mutate({ id: lotId, reason: incompleteReason.trim() }, {
                                onSuccess: (r) => {
                                    setIncompleteOpen(false);
                                    setIncompleteReason("");
                                    if (r.outcome === "ACCEPTED") {
                                        toast.success(`Lot accepted with the sample unfinished (${r.approval_number})`);
                                        navigate({ to: "/production/material-lots" });
                                    } else {
                                        toast.success(`Sent for approval (${r.approval_number}) · the lot waits under inspection`);
                                    }
                                },
                                onError: (e: unknown) => {
                                    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
                                    toast.error(detail ?? "Could not accept lot");
                                },
                            })}>
                            {canAcceptIncomplete ? "Accept" : "Ask for approval"}
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>
            <ExtendShelfLifeDialog
                lotId={String(lot.id)}
                lotNumber={lot.lot_number}
                currentExpiration={lot.expiration_date}
                open={extendOpen}
                onOpenChange={setExtendOpen}
            />
        </div>
    );
}

function DwiLaunch({ samplePlan, lotId, navigate }: {
    samplePlan: Schema<"SamplePlanResponse">;
    lotId: string;
    navigate: ReturnType<typeof useNavigate>;
}) {
    return (
        <div className="space-y-3">
            <p className="text-sm text-muted-foreground">
                This receiving step has digital work instructions. Run the inspection through the operator runtime.
            </p>
            <Button
                disabled={!samplePlan.step_id || !samplePlan.step_execution_id}
                onClick={() =>
                    navigate({
                        to: "/operator/steps/$stepId/substeps",
                        params: { stepId: String(samplePlan.step_id) },
                        search: { execution: String(samplePlan.step_execution_id), material_lot: lotId, at: 0 },
                    })
                }
            >
                Run Inspection (DWI)
            </Button>
        </div>
    );
}
