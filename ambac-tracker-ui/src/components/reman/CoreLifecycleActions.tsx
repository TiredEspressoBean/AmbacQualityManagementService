/** Scrap a core, reopen one, and record that its core credit was issued — the core
 *  page's less frequent actions.
 *
 * Each is a dialog the page opens from its More menu; the page owns `open`. Each also
 * exports whether it is offered for this core and user, so the menu lists only what
 * the dialog would accept.
 */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { useScrapCore } from "@/hooks/useScrapCore";
import { api } from "@/lib/api/generated";
import { getCookie } from "@/lib/utils";
import { isScrappable } from "@/lib/reman/core-stages";
import { apiErrorMessage } from "@/lib/api/describeApiError";

function detailOf(err: unknown, fallback: string) {
    const d = apiErrorMessage(err);
    return d ?? fallback;
}

type DialogProps = { open: boolean; onOpenChange: (open: boolean) => void };

/** Scrap is offered at the stages the unit is still here, to holders of scrap_core. */
export function canScrapCore(core: { scrappable?: boolean | null } | undefined,
                             has: (perm: string) => boolean): boolean {
    return isScrappable(core) && has("scrap_core");
}

export function ScrapCoreDialog({ core, open, onOpenChange }: DialogProps & {
    core: { id: string | number; core_number?: string; status?: string; fulfilment_mode?: string };
}) {
    const [reason, setReason] = useState("");
    const scrap = useScrapCore();
    const theirs = core.fulfilment_mode === "REPAIR_RETURN";
    const close = (o: boolean) => { onOpenChange(o); if (!o) setReason(""); };

    const submit = () =>
        scrap.mutate(
            { id: String(core.id), reason: reason.trim() },
            {
                onSuccess: () => { toast.success(`${core.core_number ?? "Core"} scrapped`); close(false); },
                onError: (e) => toast.error(detailOf(e, "Could not scrap the core.")),
            },
        );

    return (
        <Dialog open={open} onOpenChange={close}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Scrap {core.core_number}</DialogTitle>
                    <DialogDescription>
                        The unit is beyond use. This ends it — its part is scrapped with it, and
                        its work order closes if nothing else on it is open.
                        {theirs && " It is the customer's unit (repair-and-return), so the reason is what they will be told."}
                    </DialogDescription>
                </DialogHeader>
                <div className="space-y-1.5">
                    <Label htmlFor="scrap-core-reason">Reason</Label>
                    <Textarea id="scrap-core-reason" rows={3} value={reason} onChange={(e) => setReason(e.target.value)}
                              placeholder="e.g. Cracked body found at teardown, beyond repair limits" />
                </div>
                <DialogFooter>
                    <Button variant="outline" onClick={() => close(false)}>Cancel</Button>
                    <Button variant="destructive" disabled={!reason.trim() || scrap.isPending} onClick={submit}>
                        {scrap.isPending ? "Scrapping…" : "Scrap core"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

/** Reopen is for a scrap or return made by mistake, by holders of reopen_core. */
export function canReopenCore(status: string | undefined, has: (perm: string) => boolean): boolean {
    return has("reopen_core") && (status === "SCRAPPED" || status === "RETURNED");
}

/** Reopen a core scrapped or returned by mistake: back to the stage it was at before,
 *  with a reason (QA Manager — reopen_core). */
export function ReopenCoreDialog({ core, open, onOpenChange }: DialogProps & {
    core: { id: string | number; core_number?: string; status?: string };
}) {
    const [reason, setReason] = useState("");
    const qc = useQueryClient();
    const close = (o: boolean) => { onOpenChange(o); if (!o) setReason(""); };
    const reopen = useMutation({
        mutationFn: () =>
            api.api_Cores_reopen_create({ reason: reason.trim() }, {
                params: { id: String(core.id) },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            toast.success(`${core.core_number ?? "Core"} reopened`);
            close(false);
            // The core, and its History — the reopen's reason shows at once, no reload.
            qc.invalidateQueries({
                predicate: (q) => ["cores", "core", "record-edits", "logs"].includes(String(q.queryKey[0])),
            });
        },
        onError: (e) => toast.error(detailOf(e, "Could not reopen the core.")),
    });

    return (
        <Dialog open={open} onOpenChange={close}>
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
                    <Button variant="outline" onClick={() => close(false)}>Cancel</Button>
                    <Button disabled={!reason.trim() || reopen.isPending} onClick={() => reopen.mutate()}>
                        {reopen.isPending ? "Reopening…" : "Reopen core"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

/** Issuing is offered while a credit value is set and not yet recorded as issued. */
export function canIssueCredit(core: { core_credit_issued?: boolean; core_credit_value?: string | null }): boolean {
    return !core.core_credit_issued && !!core.core_credit_value;
}

/** Records that the core credit was issued. Informational: the credit itself is
 *  settled in the accounting system — UQMES only keeps that it happened. Asked first,
 *  so a click meant to look records nothing. */
export function IssueCreditDialog({ core, open, onOpenChange }: DialogProps & {
    core: { id: string | number; core_number?: string; core_credit_issued?: boolean; core_credit_value?: string | null };
}) {
    const qc = useQueryClient();
    const issue = useMutation({
        mutationFn: () =>
            api.api_Cores_issue_credit_create(undefined, {
                params: { id: String(core.id) },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            onOpenChange(false);
            toast.success("Core credit recorded as issued");
            qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === "cores" || q.queryKey[0] === "core" });
        },
        onError: (e) => toast.error(detailOf(e, "Could not record the credit.")),
    });
    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Record core credit as issued{core.core_number ? ` for ${core.core_number}` : ""}?</DialogTitle>
                    <DialogDescription>
                        Credit of {core.core_credit_value}. This records that the credit was given to the
                        customer; the credit itself is settled in your accounting system.
                    </DialogDescription>
                </DialogHeader>
                <DialogFooter>
                    <Button variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
                    <Button disabled={issue.isPending} onClick={() => issue.mutate()}>
                        {issue.isPending ? "Recording…" : "Record as issued"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}
