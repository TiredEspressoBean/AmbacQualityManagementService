/** "Propose change" on an approved process: the change request, prefilled, before
 *  anything exists. The button used to create the PCR and fork the draft on the click
 *  (ruling A6, 2026-12-02): now nothing is created until the person starts it here.
 *  The rest of the request (risk, priority, customer notice) is filled in when it's
 *  submitted, once they can see what they changed (SubmitPcrDialog). */
import { useEffect, useState } from "react";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Button } from "@/components/ui/button";

export type ProposeChangeValues = { title: string; proposedChange: string; justification: string };

export function ProposeChangeDialog({ open, onOpenChange, processName, processVersion, pending, onStart }: {
    open: boolean;
    onOpenChange: (open: boolean) => void;
    processName: string;
    processVersion?: number | null;
    pending: boolean;
    onStart: (values: ProposeChangeValues) => void;
}) {
    const which = processVersion != null ? `${processName} v${processVersion}` : processName;
    const [title, setTitle] = useState("");
    const [proposedChange, setProposedChange] = useState("");
    const [justification, setJustification] = useState("");

    // Fresh each time it opens, titled after the process it changes.
    useEffect(() => {
        if (!open) return;
        setTitle(`Change to ${which}`);
        setProposedChange("");
        setJustification("");
    }, [open, which]);

    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent className="sm:max-w-lg">
                <DialogHeader>
                    <DialogTitle>Propose a change</DialogTitle>
                    <DialogDescription>
                        Starts a change request against <span className="font-medium text-foreground">{which}</span> and
                        an editable draft of it. You describe the rest when you submit it.
                    </DialogDescription>
                </DialogHeader>
                <div className="space-y-4">
                    <div className="space-y-1.5">
                        <Label htmlFor="propose-title">Title</Label>
                        <Input id="propose-title" value={title} onChange={(e) => setTitle(e.target.value)} />
                    </div>
                    <div className="space-y-1.5">
                        <Label htmlFor="propose-change">What changes (optional)</Label>
                        <Textarea id="propose-change" value={proposedChange}
                            onChange={(e) => setProposedChange(e.target.value)}
                            placeholder="e.g. Add a leak test after Assembly" />
                    </div>
                    <div className="space-y-1.5">
                        <Label htmlFor="propose-why">Why (optional)</Label>
                        <Textarea id="propose-why" value={justification}
                            onChange={(e) => setJustification(e.target.value)} />
                    </div>
                </div>
                <DialogFooter>
                    <Button variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
                    <Button disabled={pending || !title.trim()}
                        onClick={() => onStart({ title: title.trim(), proposedChange, justification })}>
                        Start change request
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}
