import { Badge } from "@/components/ui/badge";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import { Button } from "@/components/ui/button";
import { ShieldCheck, AlertTriangle, Lock, CheckCircle, Clock, PenLine } from "lucide-react";
import { useFpiCheckStatus, useFpiGetOrCreate, useFpiNewSetup, useFpiVoidPass } from "@/hooks/useFpiRecords";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useState } from "react";
import { queryOptions, useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { FpiSignOffDialog, type FpiVerdict } from "@/components/fpi-sign-off-dialog";

/** The step's production machines: a Per Equipment first piece is waived for one. */
const waiveMachinesOptions = (stepId: string | undefined) => queryOptions({
    queryKey: ["step-machines", stepId] as const,
    queryFn: () => api.api_Steps_machines_retrieve({ params: { id: stepId! } }),
});
import {
    Dialog,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { toast } from "sonner";

type FpiStatusBannerProps = {
    workOrderId: string;
    stepId: string;
    /** The part at this station. Under a Per Shift / Per Equipment scope the first
     *  piece is for its context (today's shift, the machine it runs on). */
    partId?: string;
    stepName?: string;
    /** Called when FPI status changes (e.g., after pass/fail/waive) */
    onStatusChange?: () => void;
    /** Show compact version */
    compact?: boolean;
};

/**
 * FPI banner — state-aware. It mirrors the real first-piece flow:
 *   1. Required (no record yet)      → Start FPI (operator initiates).
 *   2. In progress (first piece not  → "complete the inspection below"; the run
 *      done)                            is held, no buy-off possible yet.
 *   3. First piece complete          → an approved person signs off (pass/fail/
 *                                        waive); everyone else sees "awaiting
 *                                        buy-off".
 *   4. Satisfied (passed/waived)     → green, run released.
 *
 * Sign-off is gated server-side on `sign_off_fpi`; `can_sign_off` from
 * check-status decides whether this user sees the buy-off actions.
 */
export function FpiStatusBanner({
    workOrderId,
    stepId,
    partId,
    stepName,
    onStatusChange,
    compact = false,
}: FpiStatusBannerProps) {
    // Pass, fail and waive all go through the shared buy-off dialog, which carries
    // the step's password assurance, the co-sign switch when you signed the first
    // piece yourself, and the required fail reason. This banner's own dialogs had
    // none of the three.
    const [verdict, setVerdict] = useState<FpiVerdict | null>(null);
    const [voidOpen, setVoidOpen] = useState(false);
    const [voidReason, setVoidReason] = useState("");

    const { data: fpiStatus, isLoading, refetch } = useFpiCheckStatus(workOrderId, stepId, undefined, partId);
    const getOrCreateMutation = useFpiGetOrCreate();
    const voidMutation = useFpiVoidPass();
    const newSetupMutation = useFpiNewSetup();
    const [restartOpen, setRestartOpen] = useState(false);
    // A declared new setup re-opens the first piece (tool change, offset, crash…).
    const [setupOpen, setSetupOpen] = useState(false);
    const [setupCode, setSetupCode] = useState<string>("");
    const [setupReason, setSetupReason] = useState("");
    // A first piece waived before any part is made (qualified fixtures): the record
    // opened for the waiver.
    const [waiverId, setWaiverId] = useState<string | null>(null);
    // A Per Equipment first piece with no machine known yet is waived for a machine
    // the operator names (gate review 2026-11-11: qualified fixtures, before any part).
    const [waiveMachine, setWaiveMachine] = useState<string>("");
    const { data: waiveMachinesResp } = useQuery({
        ...waiveMachinesOptions(stepId),
        enabled: !!stepId && fpiStatus?.context_known === false && !!fpiStatus?.can_sign_off,
    });
    const waiveMachines = waiveMachinesResp?.machines ?? [];

    const afterChange = () => {
        refetch();
        onStatusChange?.();
    };

    if (isLoading) return null;
    if (!fpiStatus?.requires_fpi) return null;

    // Who the first piece is for under the step's scope: "the 28 Oct shift", "CNC-1".
    const forContext = fpiStatus.context_label ? ` for ${fpiStatus.context_label}` : "";

    const handleCreateFpi = async () => {
        try {
            await getOrCreateMutation.mutateAsync({ work_order: workOrderId, step: stepId, part: partId });
            toast.success("FPI started — first piece designated");
            setRestartOpen(false);
            afterChange();
        } catch (e: unknown) {
            toast.error(apiErrorMessage(e) ?? "Failed to start FPI");
        }
    };

    const handleNewSetup = async () => {
        if (!setupCode || (setupCode === "OTHER" && !setupReason.trim())) return;
        try {
            await newSetupMutation.mutateAsync({
                work_order: workOrderId, step: stepId, part: partId,
                reason_code: setupCode as "TOOL_CHANGE" | "OFFSET" | "CRASH" | "REPAIR" | "OTHER",
                reason: setupReason.trim(),
            });
            toast.success("New setup recorded — the next part started is a new first piece");
            setSetupOpen(false);
            setSetupCode("");
            setSetupReason("");
            afterChange();
        } catch (e: unknown) {
            toast.error(apiErrorMessage(e) ?? "Couldn't record the new setup");
        }
    };

    const handleWaiveBeforeParts = async () => {
        try {
            const res = await getOrCreateMutation.mutateAsync({
                work_order: workOrderId, step: stepId, part: partId, for_waiver: true,
                ...(waiveMachine ? { equipment: waiveMachine } : {}) });
            setWaiverId(String(res.fpi.id));
            setVerdict("WAIVE");
        } catch (e: unknown) {
            toast.error(apiErrorMessage(e) ?? "Couldn't open the first piece to waive it");
        }
    };

    const newSetupDialog = (
        <Dialog open={setupOpen} onOpenChange={setSetupOpen}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>New setup</DialogTitle>
                    <DialogDescription>
                        The setup the first piece verified has changed. Its sign-off{forContext} stays
                        on record, marked superseded, and the next part started is a new first piece
                        for QA to buy off.
                    </DialogDescription>
                </DialogHeader>
                <div className="space-y-2">
                    <Select value={setupCode} onValueChange={setSetupCode}>
                        <SelectTrigger aria-label="What changed"><SelectValue placeholder="What changed?" /></SelectTrigger>
                        <SelectContent>
                            <SelectItem value="TOOL_CHANGE">Tool change</SelectItem>
                            <SelectItem value="OFFSET">Offset adjusted</SelectItem>
                            <SelectItem value="CRASH">Crash</SelectItem>
                            <SelectItem value="REPAIR">Repair</SelectItem>
                            <SelectItem value="OTHER">Other</SelectItem>
                        </SelectContent>
                    </Select>
                    <Textarea rows={2} value={setupReason} onChange={(e) => setSetupReason(e.target.value)}
                        placeholder={setupCode === "OTHER" ? "What changed (required)" : "Details (optional)"}
                        aria-label="Details" />
                </div>
                <DialogFooter>
                    <Button variant="outline" onClick={() => setSetupOpen(false)}
                        disabled={newSetupMutation.isPending}>Cancel</Button>
                    <Button onClick={handleNewSetup}
                        disabled={!setupCode || (setupCode === "OTHER" && !setupReason.trim())
                            || newSetupMutation.isPending}>
                        {newSetupMutation.isPending ? "Recording…" : "Record new setup"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );

    // ---- Satisfied: run released --------------------------------------------
    if (fpiStatus.satisfied) {
        if (compact) return null;
        const waived = Boolean(fpiStatus.waived_fpi_id);
        const voidable = fpiStatus.can_sign_off ? fpiStatus.passed_fpi_id : null;
        const handleVoid = async () => {
            if (!voidable || !voidReason.trim()) return;
            try {
                await voidMutation.mutateAsync({ id: voidable, reason: voidReason.trim() });
                toast.success("Pass voided — the run holds until the first piece is re-inspected");
                setVoidOpen(false);
                setVoidReason("");
                afterChange();
            } catch (e: unknown) {
                toast.error(apiErrorMessage(e) ?? "Failed to void the pass");
            }
        };
        return (
            <div className="rounded-lg p-3 border bg-success/10 border-success/50">
                <div className="flex items-center gap-3">
                    <ShieldCheck className="h-5 w-5 text-success" />
                    <div className="flex-1">
                        <p className="font-medium text-sm">
                            {waived ? "First Piece Inspection waived" : "First Piece Inspection signed off"}{forContext}
                        </p>
                        <p className="text-xs text-muted-foreground">
                            {waived
                                ? "Released without a first-piece buy-off — parts can proceed through this step."
                                : "Setup verified — all parts can proceed through this step."}
                        </p>
                    </div>
                    <Button aria-haspopup="dialog" size="sm" variant="ghost" onClick={() => setSetupOpen(true)}>
                        New setup
                    </Button>
                    {voidable && (
                        <Button aria-haspopup="dialog" size="sm" variant="ghost" onClick={() => setVoidOpen(true)}>
                            Void pass
                        </Button>
                    )}
                    {/* A waiver is corrected by a new first piece (a pass by Void pass). */}
                    {fpiStatus.can_restart && (
                        <Button aria-haspopup="dialog" size="sm" variant="ghost" onClick={() => setRestartOpen(true)}>
                            Start a new first piece
                        </Button>
                    )}
                    <CheckCircle className="h-5 w-5 text-success" />
                </div>
                <Dialog open={restartOpen} onOpenChange={setRestartOpen}>
                    <DialogContent>
                        <DialogHeader>
                            <DialogTitle>Start a new first piece</DialogTitle>
                            <DialogDescription>
                                The waiver stays on record, marked superseded. The run holds{forContext} until
                                the new first piece is passed or waived. Parts already past this step are not
                                pulled back.
                            </DialogDescription>
                        </DialogHeader>
                        <DialogFooter>
                            <Button variant="outline" onClick={() => setRestartOpen(false)}
                                disabled={getOrCreateMutation.isPending}>Cancel</Button>
                            <Button onClick={handleCreateFpi} disabled={getOrCreateMutation.isPending}>
                                {getOrCreateMutation.isPending ? "Starting…" : "Start a new first piece"}
                            </Button>
                        </DialogFooter>
                    </DialogContent>
                </Dialog>
                <Dialog open={voidOpen} onOpenChange={setVoidOpen}>
                    <DialogContent>
                        <DialogHeader>
                            <DialogTitle>Void the first-piece pass</DialogTitle>
                            <DialogDescription>
                                The pass stays on record, marked voided with your reason. The step&rsquo;s
                                release is withdrawn and a new first-piece inspection opens: parts not yet
                                past this step wait until the piece is re-inspected. Parts already past it
                                are not pulled back.
                            </DialogDescription>
                        </DialogHeader>
                        <Textarea rows={3} value={voidReason} onChange={(e) => setVoidReason(e.target.value)}
                            placeholder="Why — e.g. bore read on the wrong gauge" aria-label="Reason" />
                        <DialogFooter>
                            <Button variant="outline" onClick={() => setVoidOpen(false)} disabled={voidMutation.isPending}>Cancel</Button>
                            <Button variant="destructive" onClick={handleVoid}
                                disabled={!voidReason.trim() || voidMutation.isPending}>
                                {voidMutation.isPending ? "Voiding…" : "Void pass"}
                            </Button>
                        </DialogFooter>
                    </DialogContent>
                </Dialog>
                {newSetupDialog}
            </div>
        );
    }

    const pendingId = fpiStatus.pending_fpi_id;
    // The parts making up the pending first piece, and how many it takes.
    const pieces = fpiStatus.first_piece_parts ?? [];
    const quantity = fpiStatus.quantity ?? 1;
    const piecesNote = quantity > 1
        ? ` First piece: ${pieces.length} of ${quantity} parts started${pieces.length ? ` (${pieces.map((p) => p.label).join(", ")})` : ""}.`
        : "";
    const partLabel = fpiStatus.designated_part_label;
    // Every piece of it, not just the first started.
    const pieceLabels = pieces.length ? pieces.map((p) => p.label) : (
        fpiStatus.designated_part_label ? [fpiStatus.designated_part_label] : []);
    const firstPiece = pieceLabels.length ? `first piece (${pieceLabels.join(", ")})` : "first piece";
    // Places still open in the set: those parts may start now as part of it.
    const openPlaces = Math.max(0, quantity - pieces.length);

    const isPending = fpiStatus.has_pending;
    const ready = fpiStatus.first_piece_ready;
    const canSignOff = fpiStatus.can_sign_off;

    // Pick the banner's shape from the flow state.
    let icon = <Lock className="h-5 w-5 text-warning" />;
    let title = `First Piece Inspection Required${forContext}`;
    let detail = "Start FPI to designate the first piece and hold the run until buy-off.";
    let actions: React.ReactNode = null;

    if (fpiStatus.context_known === false) {
        // Per Equipment, and nothing says which machine this part runs on.
        title = "First Piece Inspection Required — machine not recorded";
        detail = "This step needs a first piece per machine. Pick the machine at Start Work; the first part started on it opens its first piece.";
        actions = compact ? <Badge variant="secondary">FPI required</Badge> : (
            canSignOff && waiveMachines.length > 0 ? (
                <div className="flex items-center gap-2">
                    <Select value={waiveMachine} onValueChange={setWaiveMachine}>
                        <SelectTrigger className="h-8 w-44" aria-label="Machine to waive for">
                            <SelectValue placeholder="Machine…" />
                        </SelectTrigger>
                        <SelectContent>
                            {waiveMachines.map((m) => (
                                <SelectItem key={m.id} value={String(m.id)}>{m.name}</SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                    <Button size="sm" variant="outline" onClick={handleWaiveBeforeParts}
                        disabled={!waiveMachine || getOrCreateMutation.isPending}>
                        Waive for this machine
                    </Button>
                </div>
            ) : null
        );
    } else if (!isPending) {
        detail = "Starting the first part opens the first piece and calls QA; the rest wait for the buy-off.";
        actions = !compact ? (
            <div className="flex items-center gap-2">
                <Button size="sm" onClick={handleCreateFpi} disabled={getOrCreateMutation.isPending}>
                    Start FPI
                </Button>
                {/* A first piece may be waived before any part is made (qualified fixtures). */}
                {canSignOff && (
                    <Button size="sm" variant="outline" onClick={handleWaiveBeforeParts}
                        disabled={getOrCreateMutation.isPending}>
                        Waive
                    </Button>
                )}
            </div>
        ) : <Badge variant="secondary">FPI required</Badge>;
    } else if (!ready) {
        // First piece designated but its inspection isn't finished yet.
        icon = <Clock className="h-5 w-5 text-warning" />;
        title = "First Piece Inspection in progress";
        detail = openPlaces > 0
            ? `${openPlaces} more part${openPlaces === 1 ? "" : "s"} can start as part of the first piece; the rest wait for QA's buy-off.${piecesNote}`
            : `Complete the ${firstPiece} inspection below — other parts can't start until it's bought off.${piecesNote}`;
        actions = compact ? <Badge variant="secondary">FPI in progress</Badge> : null;
    } else if (canSignOff) {
        // First piece complete; this user may buy off.
        icon = <PenLine className="h-5 w-5 text-info" />;
        title = "First piece ready for buy-off";
        detail = `Review the ${firstPiece} results below, then sign off to release the run.`;
        actions = !compact ? (
            <div className="flex items-center gap-2">
                <Button
                    size="sm"
                    onClick={() => setVerdict("PASS")}
                    className="bg-success text-success-foreground hover:bg-success/90"
                >
                    <PenLine className="h-4 w-4 mr-1" />
                    Sign off &amp; pass
                </Button>
                <Button size="sm" variant="destructive" onClick={() => setVerdict("FAIL")}>
                    <AlertTriangle className="h-4 w-4 mr-1" />
                    Fail
                </Button>
                <Button size="sm" variant="outline" onClick={() => setVerdict("WAIVE")}>
                    Waive
                </Button>
            </div>
        ) : <Badge variant="secondary">Awaiting buy-off</Badge>;
    } else {
        // First piece complete; this user is not an approver.
        icon = <Clock className="h-5 w-5 text-warning" />;
        title = "First piece complete — awaiting buy-off";
        detail = `${pieceLabels.length ? `The first piece (${pieceLabels.join(", ")})` : "The first piece"} is ready for an authorized sign-off before the run can proceed.`;
        actions = compact ? <Badge variant="secondary">Awaiting buy-off</Badge> : null;
    }

    return (
        <>
            <div className="rounded-lg p-3 border bg-warning/10 border-warning/50">
                <div className="flex items-center gap-3">
                    {icon}
                    <div className="flex-1">
                        <p className="font-medium text-sm">
                            {title}
                            {stepName && <span className="text-muted-foreground"> at {stepName}</span>}
                        </p>
                        <p className="text-xs text-muted-foreground">{detail}</p>
                    </div>
                    {actions}
                </div>
            </div>

            {verdict && (pendingId || waiverId) && (
                <FpiSignOffDialog
                    key={verdict}
                    open
                    onOpenChange={(v) => { if (!v) { setVerdict(null); setWaiverId(null); } }}
                    fpiId={(pendingId || waiverId)!}
                    canSignOff={canSignOff}
                    partLabel={partLabel ?? null}
                    verdict={verdict}
                    onSigned={() => { setVerdict(null); setWaiverId(null); afterChange(); }}
                />
            )}
        </>
    );
}

