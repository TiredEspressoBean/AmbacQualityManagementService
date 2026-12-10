import { useState } from "react";
import { Button } from "@/components/ui/button";
import { CheckCircle2, XCircle, Ban } from "lucide-react";
import { toast } from "sonner";
import { ReasonPromptDialog } from "./ReasonPromptDialog";
import { PcrOutOfDateDialog } from "./PcrConflictDialog";
import {
    useApprovePcr, useRejectPcr, useCancelPcr, PcrOutOfDateError,
} from "@/hooks/useChangeControlActions";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { useTenantContext } from "@/components/tenant-provider";
import { useApprovalRequestsFor } from "@/hooks/useApprovalRequestsFor";

type Props = { pcrId: string; status: string };

export function PcrActions({ pcrId, status }: Props) {
    const [rejectOpen, setRejectOpen] = useState(false);
    const [cancelOpen, setCancelOpen] = useState(false);
    const [outOfDate, setOutOfDate] = useState<string | null>(null);

    const approve = useApprovePcr();
    const reject = useRejectPcr();
    const cancel = useCancelPcr();
    const { has } = usePermissionSet();
    const { isRegulated } = useTenantContext();
    const { data: approvalRequests } = useApprovalRequestsFor("processchangerequest", pcrId);

    // All PCR lifecycle transitions are state changes on the PCR row, so
    // `change_processchangerequest` is the canonical gate — matches
    // `action_permissions` on the viewset.
    const canChange = has("change_processchangerequest");
    const isApprovable = canChange && (status === "SUBMITTED" || status === "UNDER_REVIEW");
    const isCancellable = canChange && (status === "DRAFT" || status === "SUBMITTED" || status === "UNDER_REVIEW");

    // REGULATED mode: the manual approve endpoint is a finalizer, not
    // an override. While the ApprovalRequest is still collecting
    // signatures the backend would 403 — disable the button up front
    // and say why. The signature cascade auto-finalizes when the last
    // signature lands, so for most flows this button never gets used
    // in REGULATED; it exists for confirm/retry after a cascade hiccup.
    const latestAr = approvalRequests?.[0] ?? null;
    const regulatedSignaturesPending =
        isRegulated && latestAr !== null && latestAr.status === "PENDING";

    if (!isApprovable && !isCancellable) return null;

    return (
        <div className="flex gap-2">
            {isApprovable && (
                <>
                    <Button
                        size="sm"
                        onClick={async () => {
                            try {
                                await approve.mutateAsync({ id: pcrId });
                                toast.success("PCR approved");
                            } catch (e) {
                                if (e instanceof PcrOutOfDateError) {
                                    setOutOfDate(e.message);
                                    return;
                                }
                                toast.error("Approve failed", { description: e instanceof Error ? e.message : undefined });
                            }
                        }}
                        disabled={approve.isPending || regulatedSignaturesPending}
                        title={
                            regulatedSignaturesPending
                                ? "Regulated mode: approval finalizes automatically once all required signatures are collected."
                                : undefined
                        }
                    >
                        <CheckCircle2 className="h-4 w-4 mr-2" />
                        {approve.isPending
                            ? "Approving…"
                            : regulatedSignaturesPending
                                ? "Awaiting signatures"
                                : isRegulated && latestAr?.status === "APPROVED"
                                    ? "Finalize approval"
                                    : "Approve"}
                    </Button>
                    <Button aria-haspopup="dialog" size="sm" variant="destructive" onClick={() => setRejectOpen(true)}>
                        <XCircle className="h-4 w-4 mr-2" />
                        Reject
                    </Button>
                </>
            )}
            {isCancellable && (
                <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setCancelOpen(true)}>
                    <Ban className="h-4 w-4 mr-2" />
                    Cancel
                </Button>
            )}

            <ReasonPromptDialog
                open={rejectOpen}
                onOpenChange={setRejectOpen}
                title="Reject PCR"
                description="Provide a reason — this will be visible to the submitter."
                placeholder="Why is this change being rejected?"
                confirmLabel="Reject"
                confirmVariant="destructive"
                pending={reject.isPending}
                onSubmit={async (reason) => {
                    try {
                        await reject.mutateAsync({ id: pcrId, reason });
                        toast.success("PCR rejected");
                        setRejectOpen(false);
                    } catch (e) {
                        toast.error("Reject failed", { description: e instanceof Error ? e.message : undefined });
                    }
                }}
            />
            <ReasonPromptDialog
                open={cancelOpen}
                onOpenChange={setCancelOpen}
                title="Cancel the change"
                description="This cancels the whole change: this request and its order, if one was made, with any approvals still open. The draft is archived. Say why — it's recorded."
                placeholder="Why the change is being cancelled"
                confirmLabel="Cancel the change"
                required
                pending={cancel.isPending}
                onSubmit={async (reason) => {
                    try {
                        await cancel.mutateAsync({ id: pcrId, reason });
                        toast.success("PCR cancelled");
                        setCancelOpen(false);
                    } catch (e) {
                        toast.error("Cancel failed", { description: e instanceof Error ? e.message : undefined });
                    }
                }}
            />
            <PcrOutOfDateDialog
                open={outOfDate !== null}
                onOpenChange={(open) => { if (!open) setOutOfDate(null); }}
                pcrId={pcrId}
                message={outOfDate}
                status={status}
            />
        </div>
    );
}
