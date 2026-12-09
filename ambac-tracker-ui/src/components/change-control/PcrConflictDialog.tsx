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
};

/**
 * Rendered when approving a PCR (or implementing its PCO) is refused because the
 * routing changed since the change was proposed — another change shipped. Nothing is
 * merged automatically (user ruling 2026-12-09): "Bring up to date" forks a fresh
 * draft from the current routing, keeps what was proposed before beside it for the
 * author to re-make, and sends the change for approval again. Regulated change control
 * wants that done by a person on the routing as it stands (IATF 16949 / AS9100 8.5.6).
 */
export function PcrOutOfDateDialog({ open, onOpenChange, pcrId, message }: Props) {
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
                        up to date: a fresh draft is made from the current routing, what you proposed
                        before is shown beside it so you can make the edits again, and the change goes
                        for approval again — approvals already given are withdrawn.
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
