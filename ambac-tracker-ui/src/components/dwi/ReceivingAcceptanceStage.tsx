import { useMemo, useState } from "react";
import { useRetrieveErrorTypes } from "@/hooks/useRetrieveErrorTypes";
import { recordedDefectReason, withRecordedDefects } from "@/lib/receiving-tally";
import { useNavigate } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { api } from "@/lib/api/generated";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import {
    useSamplePlan, useAcceptLot, useRejectLot, useRecordBulk, useRaiseScar, materialLotOptions } from "@/hooks/useReceivingMutations";
import { RejectDispositionDialog, rejectOutcomeMessage, type RejectDispositionValues } from "@/components/reject-disposition-dialog";

/** A measurement the operator captured in the DWI, flattened for verdict math. */
export type CapturedMeasurement = {
    definition_id: string;
    value_numeric: number | null;
    value_pass_fail: string | null;
};

type Verdict = "accept" | "reject" | "pending";

/** Client-side Z1.9 verdict. Discriminated on `state` so the "pending" case
 *  (readings still being captured) doesn't carry the computed x̄/s/k stats. */
type VariablesVerdict =
    | { state: "pending"; recorded: number }
    | {
        state: "accept" | "reject";
        mean: number;
        s: number;
        qu: number | null;
        ql: number | null;
        k: number;
        recorded: number;
    };

/**
 * The acceptance decision, rendered as the final stage of a receiving DWI so
 * the inspector never leaves the guided runtime. Family-aware:
 *  - attribute (C=0 / Z1.4): the inspector records defectives found in the
 *    sample → verdict vs Ac/Re.
 *  - variables (Z1.9): verdict computed from the readings captured in-flow
 *    (x̄/s vs k).
 *  - holistic / no plan: pass/fail from the captured measurements.
 *
 * Accept → transitions the lot. Reject → the guided disposition step (reason /
 * qty / RTV+SCAR) right here, then transitions + opens the nonconformance.
 * Reuses the existing receiving services; no new backend.
 */
type ServerVerdict = {
    status: string;
    is_variables: boolean;
    sample_size: number | null;
    accept_number: number | null;
    reject_number: number | null;
    k: number | null;
    defectives: number;
    units_recorded: number;
    readings: number;
};

export function ReceivingAcceptanceStage({
    lotId,
    capturedMeasurements,
    capturedDefectTypeIds = [],
    flushCaptures,
    unitMode = false,
}: {
    lotId: string;
    capturedMeasurements: CapturedMeasurement[];
    /** Defects captured in this run, not yet saved: counted in the preview, saved at
     *  Accept / Reject — the review is a preview, not a commit. */
    capturedDefectTypeIds?: string[];
    /** Persist the DWI captures to the QR. Returns false if the flush failed. */
    flushCaptures: () => Promise<boolean>;
    /** Unit-by-unit (Z1.9): the sample's readings are on the server, so the
     *  verdict comes from the evaluate_receiving endpoint, not client memory. */
    unitMode?: boolean;
}) {
    const navigate = useNavigate();

    const lotQuery = useQuery(materialLotOptions(lotId));
    const lot = lotQuery.data;

    const { data: samplePlan } = useSamplePlan(lotId);
    const characteristics = samplePlan?.characteristics ?? [];
    const n = samplePlan?.sample_size ?? 0;
    const ac = samplePlan?.accept_number ?? 0;
    const re = samplePlan?.reject_number ?? 1;
    const isVariables = samplePlan?.method === "K_SINGLE" || samplePlan?.k != null;
    const varChar = isVariables
        ? characteristics.find((c) => String(c.id) === String(samplePlan?.variables_characteristic_id))
        : undefined;

    // Bulk (attribute): defects tallied by RIP characteristic (the "type"),
    // summed for the Ac/Re decision (the "amount"). Falls back to a single
    // total when the plan defines no characteristics.
    const [defectByChar, setDefectByChar] = useState<Record<string, string>>({});
    const [defectTotal, setDefectTotal] = useState("0");
    const [rejectOpen, setRejectOpen] = useState(false);
    const [busy, setBusy] = useState(false);
    const [flushed, setFlushed] = useState(false);
    const [evaluating, setEvaluating] = useState(false);
    const [serverVerdict, setServerVerdict] = useState<ServerVerdict | null>(null);

    const acceptMut = useAcceptLot();
    const rejectMut = useRejectLot();
    const recordBulkMut = useRecordBulk();
    const scarMut = useRaiseScar();
    // A SCAR is a supplier-tagged CAPA; raise_scar is gated by initiate_capa
    // server-side (MaterialLotViewSet.action_permissions).
    const canInitiateCapa = usePermissionSet().has("initiate_capa");
    // Rejecting a whole lot back to the vendor is its own permission; without it the
    // dialog sends a request to QA instead.
    const canRejectWholeLot = usePermissionSet().has("reject_whole_lot");
    // Accepting or rejecting a lot is its own perm (inspect_materiallot; ruling 2026-12-01).
    const canInspect = usePermissionSet().has("inspect_materiallot");

    // Persist the DWI captures exactly once — _handle_measurement isn't
    // idempotent (each submit creates a new MeasurementResult), so a second
    // flush would duplicate this unit's readings.
    async function ensureFlushed(): Promise<boolean> {
        if (flushed) return true;
        const ok = await flushCaptures();
        if (ok) setFlushed(true);
        return ok;
    }

    // Unit-by-unit: flush the final reading, then ask the server for the
    // family-correct verdict over all recorded units (attribute defective-unit
    // count / Z1.9 x̄·s vs k).
    async function evaluateOnServer() {
        setEvaluating(true);
        try {
            if (!(await ensureFlushed())) { toast.error("Could not save the reading"); return; }
            setServerVerdict(
                await api.api_MaterialLots_evaluate_receiving_retrieve({ params: { id: lotId } }),
            );
        } catch {
            toast.error("Could not evaluate the lot");
        } finally {
            setEvaluating(false);
        }
    }

    // Z1.9 verdict from the readings the operator captured for the measured
    // characteristic (x̄/s vs k). Mirrors the receiving page's advisory logic.
    const variablesVerdict: VariablesVerdict | null = useMemo(() => {
        if (!isVariables || !varChar || samplePlan?.k == null) return null;
        const vals = capturedMeasurements
            .filter((m) => String(m.definition_id) === String(varChar.id) && m.value_numeric != null)
            .map((m) => m.value_numeric as number);
        if (vals.length < Math.max(n, 2)) return { state: "pending", recorded: vals.length };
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
        return { state: accept ? "accept" : "reject", mean, s, qu, ql, k, recorded: vals.length };
    }, [isVariables, varChar, samplePlan, capturedMeasurements, n]);

    // Attribute (bulk): tally defects by RIP characteristic when the plan has
    // them, else a single total. The sum is the defect "amount" checked vs Ac/Re.
    const hasPlan = n > 0;
    const useByChar = !isVariables && hasPlan && characteristics.length > 0;
    // The inspector's own failing readings are defects already found: each
    // characteristic's count starts at (and can't go below) the out-of-spec readings
    // captured for it. Otherwise skipping the tally accepted a lot the reading failed.
    const failedByChar = useMemo(() => {
        const out: Record<string, number> = {};
        const chars = samplePlan?.characteristics ?? [];
        for (const m of capturedMeasurements) {
            const c = chars.find((ch) => String(ch.id) === String(m.definition_id));
            let failed = m.value_pass_fail === "FAIL";
            if (!failed && c && m.value_numeric != null && c.nominal != null) {
                const hi = c.upper_tol != null ? c.nominal + c.upper_tol : null;
                const lo = c.lower_tol != null ? c.nominal - c.lower_tol : null;
                failed = (hi != null && m.value_numeric > hi) || (lo != null && m.value_numeric < lo);
            }
            if (failed) out[String(m.definition_id)] = (out[String(m.definition_id)] ?? 0) + 1;
        }
        return out;
    }, [capturedMeasurements, samplePlan]);
    const capturedFailures = Object.values(failedByChar).reduce((a, b) => a + b, 0);
    const countFor = (id: string) => Math.max(parseInt(defectByChar[id]) || 0, failedByChar[id] ?? 0);
    // Recorded on the report already, plus captured in this run (saved at Accept / Reject).
    const { data: errorTypesResp } = useRetrieveErrorTypes();
    const typeName = (id: string) =>
        ((errorTypesResp?.results ?? []) as { id: string; error_name: string }[]).find((t) => String(t.id) === id)?.error_name ?? "a defect";
    const recordedDefects = [...new Set([...(samplePlan?.recorded_defects ?? []), ...capturedDefectTypeIds.map(typeName)])];
    const counted = useByChar
        ? characteristics.reduce((sum, c) => sum + countFor(String(c.id)), 0)
        : Math.max(parseInt(defectTotal) || 0, capturedFailures);
    const bd = withRecordedDefects(counted, recordedDefects);
    const defectBreakdown = useByChar
        ? characteristics
            .filter((c) => countFor(String(c.id)) > 0)
            .map((c) => `${c.label}: ${countFor(String(c.id))}`)
            .join(", ")
        : "";
    const attributeVerdict: Verdict = bd >= re ? "reject" : bd <= ac ? "accept" : "pending";

    const verdict: Verdict = unitMode
        // Unit-by-unit: the server owns the verdict (all units live in the DB).
        ? (serverVerdict
            ? (serverVerdict.status === "PASS" ? "accept" : serverVerdict.status === "FAIL" ? "reject" : "pending")
            : "pending")
        : isVariables
            ? (variablesVerdict?.state ?? "pending")
            : hasPlan
                ? attributeVerdict
                // Holistic (no sampling plan): fall out of the captured measurements.
                : capturedMeasurements.some((m) => m.value_pass_fail === "FAIL")
                    ? "reject"
                    : "accept";

    async function finishAccept() {
        setBusy(true);
        try {
            if (!(await ensureFlushed())) { toast.error("Could not save inspection captures"); return; }
            // Persist the attribute count so the QR carries defectives_found and the
            // server-side acceptance evaluation matches.
            if (!isVariables && hasPlan) {
                try { await recordBulkMut.mutateAsync({ id: lotId, defectives_found: counted }); } catch { /* non-fatal */ }
            }
            await acceptMut.mutateAsync({ id: lotId });
            toast.success("Lot accepted");
            navigate({ to: "/production/receiving-inspection/$lotId", params: { lotId } });
        } catch {
            // The global mutation handler toasts the server's reason (a failed
            // inspection, an expired lot); a second generic toast here only buried it.
        } finally {
            setBusy(false);
        }
    }

    // Reject = open a nonconformance, not just a status flip. Mirrors the
    // receiving page: reject the lot, open a QuarantineDisposition linked to the
    // resulting report, optionally raise a SCAR.
    async function confirmReject(values: RejectDispositionValues) {
        setBusy(true);
        try {
            if (!(await ensureFlushed())) { toast.error("Could not save inspection captures"); return; }
            if (!isVariables && hasPlan) {
                try { await recordBulkMut.mutateAsync({ id: lotId, defectives_found: counted }); } catch { /* non-fatal */ }
            }
            // One call: the server rejects (all, or the bad pieces split off) and opens the
            // disposition with it — no second request to fail half-way.
            const res = await rejectMut.mutateAsync({
                id: lotId,
                disposition_type: values.disposition_type,
                severity: values.severity,
                description: values.description,
                rejected_quantity: values.rejected_quantity,
                whole_lot: values.whole_lot,
            });
            // Non-fatal but NOT silent — the reject already committed, so we
            // don't roll back, but the user asked for a SCAR and needs to know
            // it didn't happen (e.g. missing initiate_capa → 403).
            let scarFailed = false;
            if (values.raise_scar && lot?.supplier) {
                try { await scarMut.mutateAsync({ id: lotId }); } catch { scarFailed = true; }
            }
            toast.success(rejectOutcomeMessage(res));
            if (scarFailed) {
                toast.error("Lot rejected, but the SCAR could not be raised — ask QA to raise it.");
            }
            navigate({ to: "/production/receiving-inspection/$lotId", params: { lotId } });
        } catch {
            // The global mutation handler toasts the server's reason.
        } finally {
            setBusy(false);
            setRejectOpen(false);
        }
    }

    const verdictBadge =
        verdict === "accept" ? <Badge className="bg-success text-success-foreground hover:bg-success">ACCEPT</Badge>
            : verdict === "reject" ? <Badge variant="destructive">REJECT</Badge>
                : <Badge variant="outline">In progress</Badge>;

    return (
        <div className="rounded-lg border bg-card p-5 space-y-4">
            <div className="flex items-center gap-3">
                <h2 className="text-lg font-semibold">Lot acceptance</h2>
                {verdictBadge}
                {samplePlan && (
                    <span className="text-xs text-muted-foreground">
                        {samplePlan.strategy}
                        {samplePlan.inspection_level ? ` · level ${samplePlan.inspection_level}` : ""}
                        {samplePlan.severity ? ` · ${samplePlan.severity}` : ""}
                    </span>
                )}
            </div>

            {/* Attribute (C=0 / Z1.4): the inspector records defectives in the sample. */}
            {!isVariables && hasPlan && (
                <div className="space-y-2">
                    {useByChar ? (
                        <>
                            <div className="text-sm font-medium">Defects found by characteristic (sample of {n})</div>
                            <div className="space-y-1.5">
                                {characteristics.map((c) => (
                                    <div key={c.id} className="flex items-center gap-2 text-sm">
                                        <span className="w-48 text-muted-foreground">{c.label}</span>
                                        <Input
                                            className="w-20" type="number" min={failedByChar[String(c.id)] ?? 0}
                                            placeholder={String(failedByChar[String(c.id)] ?? 0)}
                                            value={defectByChar[String(c.id)] ?? ""}
                                            onChange={(e) => setDefectByChar((p) => ({ ...p, [String(c.id)]: e.target.value }))}
                                        />
                                        <span className="text-xs text-muted-foreground">
                                            defective
                                            {failedByChar[String(c.id)] ? ` · at least ${failedByChar[String(c.id)]} from your readings` : ""}
                                        </span>
                                    </div>
                                ))}
                            </div>
                        </>
                    ) : (
                        <div className="flex items-center gap-2 text-sm">
                            <span>Defectives found in the sample of <b>{n}</b></span>
                            <Input
                                className="w-24" type="number" min={capturedFailures} value={defectTotal}
                                onChange={(e) => setDefectTotal(e.target.value)}
                            />
                        </div>
                    )}
                    <p className={`text-sm font-medium ${verdict === "reject" ? "text-destructive" : verdict === "accept" ? "text-success" : "text-muted-foreground"}`}>
                        Total defective: {bd}{recordedDefectReason(counted, recordedDefects)} · Accept ≤ {ac} · Reject ≥ {re}
                        {verdict === "reject" && " — will REJECT"}
                        {verdict === "accept" && " — will ACCEPT"}
                    </p>
                </div>
            )}

            {/* Unit-by-unit: server-authoritative verdict over all recorded units. */}
            {unitMode && (
                <div className="space-y-2 text-sm">
                    {serverVerdict ? (
                        <div className="text-muted-foreground space-y-0.5">
                            {serverVerdict.is_variables ? (
                                <div>
                                    <b>{serverVerdict.readings}</b> of {serverVerdict.sample_size} readings recorded · k = <b>{serverVerdict.k}</b>
                                </div>
                            ) : (
                                <div>
                                    <b>{serverVerdict.defectives}</b> defective of {serverVerdict.units_recorded} units · Accept ≤ {serverVerdict.accept_number} · Reject ≥ {serverVerdict.reject_number}
                                </div>
                            )}
                            <div>Evaluated verdict: <b>{serverVerdict.status}</b></div>
                        </div>
                    ) : (
                        <p className="text-muted-foreground">
                            Record this unit's reading, then evaluate the lot over all {n} sampled units.
                        </p>
                    )}
                    {verdict === "pending" && (
                        <Button variant="outline" size="sm" disabled={evaluating || busy} onClick={evaluateOnServer}>
                            {evaluating ? "Evaluating…" : serverVerdict ? "Re-evaluate" : "Record reading & evaluate lot"}
                        </Button>
                    )}
                </div>
            )}

            {/* Variables (Z1.9), single-pass: verdict from the readings captured in-flow. */}
            {isVariables && !unitMode && (
                <div className="text-sm">
                    {variablesVerdict && variablesVerdict.state !== "pending" ? (
                        <div className="text-muted-foreground space-y-0.5">
                            <div>Measured <b>{varChar?.label}</b> · x̄ = {variablesVerdict.mean.toFixed(4)} · s = {variablesVerdict.s.toFixed(4)}</div>
                            {variablesVerdict.qu != null && <div>QU = (USL−x̄)/s = {variablesVerdict.qu.toFixed(3)}</div>}
                            {variablesVerdict.ql != null && <div>QL = (x̄−LSL)/s = {variablesVerdict.ql.toFixed(3)}</div>}
                            <div>k = {variablesVerdict.k.toFixed(3)} · accept if index ≥ k</div>
                        </div>
                    ) : (
                        <p className="text-muted-foreground">
                            Capture all {n} readings of {varChar?.label ?? "the characteristic"} to compute the verdict
                            ({variablesVerdict?.recorded ?? 0}/{n} recorded).
                        </p>
                    )}
                </div>
            )}

            {!hasPlan && !isVariables && (
                <p className="text-sm text-muted-foreground">
                    Disposition from the recorded inspection result.
                </p>
            )}

            {canInspect ? (
            <div className="flex gap-2 border-t pt-4">
                <Button
                    className="h-11 min-w-32"
                    disabled={busy || verdict !== "accept"}
                    onClick={finishAccept}
                >
                    Accept lot
                </Button>
                <Button
                    variant="destructive" className="h-11 min-w-32"
                    disabled={busy}
                    onClick={() => setRejectOpen(true)}
                >
                    Reject lot
                </Button>
            </div>
            ) : (
                <p className="border-t pt-4 text-sm text-muted-foreground">
                    Accepting or rejecting the lot is for incoming inspectors.
                </p>
            )}

            <RejectDispositionDialog
                open={rejectOpen}
                onOpenChange={setRejectOpen}
                lotNumber={lot?.lot_number ?? lotId}
                supplierName={lot?.supplier_name}
                hasSupplier={!!lot?.supplier}
                canRaiseScar={canInitiateCapa}
                quantity={Number(lot?.quantity ?? 0)}
                defectives={isVariables ? undefined : bd}
                defectivesReason={isVariables ? "" : recordedDefectReason(counted, recordedDefects)}
                sampleSize={hasPlan ? n : undefined}
                acceptNumber={ac}
                defectBreakdown={defectBreakdown || undefined}
                submitting={busy}
                onConfirm={confirmReject}
                canRejectWholeLot={canRejectWholeLot}
                unitOfMeasure={lot?.unit_of_measure}
            />
        </div>
    );
}
