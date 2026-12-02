/** Scrap a core, and record that its core credit was issued — core detail's actions.
 *
 * Both were inert: "Scrap" navigated to a /reman/cores/$id/scrap route that never
 * existed (and was offered only at RECEIVED), and "Issue Credit" had no handler.
 */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { DollarSign, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { useScrapCore } from "@/hooks/useScrapCore";
import { api } from "@/lib/api/generated";
import { getCookie } from "@/lib/utils";
import { isScrappable } from "@/lib/reman/core-stages";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import { usePermissionSet } from "@/hooks/useMyPermissions";

function detailOf(err: unknown, fallback: string) {
    const d = apiErrorMessage(err);
    return d ?? fallback;
}

export function ScrapCoreButton({ core }: {
    core: { id: string | number; core_number?: string; status?: string; fulfilment_mode?: string };
}) {
    const [open, setOpen] = useState(false);
    const [reason, setReason] = useState("");
    const scrap = useScrapCore();
    // Who may scrap a core is the shop's choice, through the scrap_core perm.
    const canScrap = usePermissionSet().has("scrap_core");
    if (!isScrappable(core.status) || !canScrap) return null;
    const theirs = core.fulfilment_mode === "REPAIR_RETURN";

    const submit = () =>
        scrap.mutate(
            { id: String(core.id), reason: reason.trim() },
            {
                onSuccess: () => { toast.success(`${core.core_number ?? "Core"} scrapped`); setOpen(false); setReason(""); },
                onError: (e) => toast.error(detailOf(e, "Could not scrap the core.")),
            },
        );

    return (
        <>
            <Button aria-haspopup="dialog" variant="destructive" onClick={() => setOpen(true)}>
                <Trash2 className="mr-2 h-4 w-4" /> Scrap
            </Button>
            <Dialog open={open} onOpenChange={(o) => { setOpen(o); if (!o) setReason(""); }}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>Scrap {core.core_number}</DialogTitle>
                        <DialogDescription>
                            The unit is beyond use. This ends it — its part is scrapped with it, and
                            its work order closes if nothing else on it is open.
                            {theirs && " It is the customer's unit (repair-and-return), so the reason is what they will be told."}
                        </DialogDescription>
                    </DialogHeader>
                    <Textarea rows={3} value={reason} onChange={(e) => setReason(e.target.value)}
                              placeholder="e.g. Cracked body found at teardown, beyond repair limits" />
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setOpen(false)}>Cancel</Button>
                        <Button variant="destructive" disabled={!reason.trim() || scrap.isPending} onClick={submit}>
                            {scrap.isPending ? "Scrapping…" : "Scrap core"}
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>
        </>
    );
}

/** Reopen a core scrapped or returned by mistake: back to the stage it was at before,
 *  with a reason (QA Manager — reopen_core; user ruling 2026-12-01). */
export function ReopenCoreButton({ core }: {
    core: { id: string | number; core_number?: string; status?: string };
}) {
    const [open, setOpen] = useState(false);
    const [reason, setReason] = useState("");
    const qc = useQueryClient();
    const canReopen = usePermissionSet().has("reopen_core");
    const reopen = useMutation({
        mutationFn: () =>
            api.api_Cores_reopen_create({ reason: reason.trim() }, {
                params: { id: String(core.id) },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            toast.success(`${core.core_number ?? "Core"} reopened`);
            setOpen(false);
            setReason("");
            // The core, and its History — the reopen's reason shows at once, no reload.
            qc.invalidateQueries({
                predicate: (q) => ["cores", "core", "record-edits", "logs"].includes(String(q.queryKey[0])),
            });
        },
        onError: (e) => toast.error(detailOf(e, "Could not reopen the core.")),
    });
    if (!canReopen || (core.status !== "SCRAPPED" && core.status !== "RETURNED")) return null;

    return (
        <>
            <Button variant="outline" aria-haspopup="dialog" onClick={() => setOpen(true)}>Reopen core…</Button>
            <Dialog open={open} onOpenChange={(o) => { setOpen(o); if (!o) setReason(""); }}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>Reopen {core.core_number}</DialogTitle>
                        <DialogDescription>
                            For a {core.status === "SCRAPPED" ? "scrap" : "return"} made by mistake. The core
                            goes back to the stage it was at before, and its part with it. A core that left on
                            a shipment is reopened by voiding the shipment instead.
                        </DialogDescription>
                    </DialogHeader>
                    <Textarea rows={3} value={reason} onChange={(e) => setReason(e.target.value)}
                              aria-label="Why it's being reopened"
                              placeholder="e.g. The mark was a casting flash, not a crack" />
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setOpen(false)}>Cancel</Button>
                        <Button disabled={!reason.trim() || reopen.isPending} onClick={() => reopen.mutate()}>
                            {reopen.isPending ? "Reopening…" : "Reopen core"}
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>
        </>
    );
}

/** Records that the core credit was issued. Informational: the credit itself is
 *  settled in the accounting system — UQMES only keeps that it happened. */
export function IssueCreditButton({ core }: {
    core: { id: string | number; core_number?: string; core_credit_issued?: boolean; core_credit_value?: string | null };
}) {
    const qc = useQueryClient();
    // Asked first: one click recorded it, beside buttons that open dialogs (walk
    // 2026-12-02 — a credit was recorded by a click meant to look).
    const [open, setOpen] = useState(false);
    const issue = useMutation({
        mutationFn: () =>
            api.api_Cores_issue_credit_create(undefined, {
                params: { id: String(core.id) },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            setOpen(false);
            toast.success("Core credit recorded as issued");
            qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === "cores" || q.queryKey[0] === "core" });
        },
        onError: (e) => toast.error(detailOf(e, "Could not record the credit.")),
    });
    if (core.core_credit_issued || !core.core_credit_value) return null;
    return (
        <>
            <Button variant="outline" aria-haspopup="dialog" onClick={() => setOpen(true)}>
                <DollarSign className="mr-2 h-4 w-4" /> Issue credit…
            </Button>
            <Dialog open={open} onOpenChange={setOpen}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>Record core credit as issued{core.core_number ? ` for ${core.core_number}` : ""}?</DialogTitle>
                        <DialogDescription>
                            Credit of {core.core_credit_value}. This records that the credit was given to the
                            customer; the credit itself is settled in your accounting system.
                        </DialogDescription>
                    </DialogHeader>
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setOpen(false)}>Cancel</Button>
                        <Button disabled={issue.isPending} onClick={() => issue.mutate()}>
                            {issue.isPending ? "Recording…" : "Record as issued"}
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>
        </>
    );
}
