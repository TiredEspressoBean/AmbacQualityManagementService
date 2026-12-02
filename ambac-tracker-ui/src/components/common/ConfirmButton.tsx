/** A button whose action is asked about first: it opens a confirm dialog naming what
 *  will happen, and only the dialog's button acts. For a step that is outward-facing,
 *  decides something for someone else, or isn't simply undone — one click did each of
 *  these (walk 2026-12-02: a SCAR raised, a bypass approved, a role removed). */
import { useState, type ReactNode } from "react";
import {
    AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
    AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";

export function ConfirmButton({
    children, title, description, confirmLabel, onConfirm, disabled, variant = "outline",
    size = "sm", className, destructive = false, ariaLabel,
}: {
    children: ReactNode;
    title: string;
    description: ReactNode;
    /** The dialog's button: the action's verb ("Raise SCAR"), not "OK". */
    confirmLabel: string;
    onConfirm: () => void;
    disabled?: boolean;
    variant?: "outline" | "ghost" | "default" | "destructive";
    size?: "sm" | "default";
    className?: string;
    destructive?: boolean;
    /** The button's accessible name when its children are only an icon. */
    ariaLabel?: string;
}) {
    const [open, setOpen] = useState(false);
    return (
        <>
            <Button size={size} variant={variant} className={className} disabled={disabled}
                    aria-haspopup="dialog" aria-label={ariaLabel} onClick={() => setOpen(true)}>
                {children}
            </Button>
            <AlertDialog open={open} onOpenChange={setOpen}>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>{title}</AlertDialogTitle>
                        <AlertDialogDescription>{description}</AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogCancel>Cancel</AlertDialogCancel>
                        <AlertDialogAction
                            className={destructive ? "bg-destructive text-destructive-foreground hover:bg-destructive/90" : undefined}
                            onClick={() => { setOpen(false); onConfirm(); }}>
                            {confirmLabel}
                        </AlertDialogAction>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </>
    );
}
