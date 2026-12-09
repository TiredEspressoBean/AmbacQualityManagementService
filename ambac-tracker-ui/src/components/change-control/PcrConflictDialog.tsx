import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { AlertTriangle, RefreshCw } from "lucide-react";
import { toast } from "sonner";
import { useBringPcrUpToDate } from "@/hooks/useChangeControlActions";

type Props = {
    open: boolean;
    onOpenChange: (open: boolean) => void;
    /** The change request to bring up to date. */
    pcrId: string | null;
    message?: string | null;
    /** The PCR's status: what bringing it up to date does depends on it (walk W2). */
    status?: string;
};

function whatHappens(status?: string): string {
    if (status === "APPROVED") {
        return "It goes back for approval, with its change order back to draft until it's approved again.";
    }
    if (status === "SUBMITTED" || status === "UNDER_REVIEW") {
        return "It stays under review, and approvals already given are withdrawn.";
    }
    return "Nobody has approved anything yet, so nothing is withdrawn.";
}

/**
 * Rendered when approving a PCR (or implementing its PCO) is refused because the
 * routing changed since the change was proposed — another change shipped. Nothing is
 * merged automatically (user ruling 2026-12-09): "Bring up to date" forks a fresh
 * draft from the current routing, keeps what was proposed before beside it for the
 * author to re-make, and sends the change for approval again. Regulated change control
 * wants that done by a person on the routing as it stands (IATF 16949 / AS9100 8.5.6).
 */
export function PcrOutOfDateDialog({ open, onOpenChange, pcrId, message, status }: Props) {
    const bring = useBringPcrUpToDate();
    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent className="sm:max-w-lg">
                <DialogHeader>
                    <DialogTitle className="flex items-center gap-2">
                        <AlertTriangle className="h-5 w-5 text-warning" />
                        The routing changed since this was proposed
                    </DialogTitle>
                    <DialogDescription>
                        {message || "Another change to this routing has shipped."} Bring the change
                        up to date: a fresh draft is made from the current routing, and what you proposed
                        before is shown beside it so you can make the edits again. {whatHappens(status)}
                    </DialogDescription>
                </DialogHeader>
                <DialogFooter>
                    <Button variant="ghost" onClick={() => onOpenChange(false)}>Not now</Button>
                    <Button
                        disabled={!pcrId || bring.isPending}
                        onClick={async () => {
                            if (!pcrId) return;
                            try {
                                await bring.mutateAsync({ id: pcrId });
                                toast.success("Brought up to date", {
                                    description: "Make the edits again in the new draft; the earlier proposal is shown on the change.",
                                });
                                onOpenChange(false);
                            } catch (e) {
                                toast.error("Couldn't bring it up to date", {
                                    description: e instanceof Error ? e.message : undefined,
                                });
                            }
                        }}
                    >
                        <RefreshCw className="h-4 w-4 mr-2" />
                        {bring.isPending ? "Bringing up to date…" : "Bring up to date"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}
