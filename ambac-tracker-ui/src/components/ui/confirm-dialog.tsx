/**
 * `confirmAction()`: the app's confirm, in place of `window.confirm`. Returns a promise
 * that settles true on the action, false on Cancel / Escape / outside click.
 *
 * The browser's confirm is unstyled, can't mark a destructive action, and blocks the
 * page. This is an AlertDialog with the same one-line contract, so a call site swaps
 * `if (window.confirm(msg))` for `if (await confirmAction({ description: msg }))`.
 *
 * One `<ConfirmHost />` is mounted at the app root (beside the Toaster); the function
 * works anywhere, including outside React hooks (a router blocker, a mutation handler).
 */
import * as React from "react";

import {
    AlertDialog,
    AlertDialogAction,
    AlertDialogCancel,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { buttonVariants } from "@/components/ui/button";

export type ConfirmOptions = {
    /** Short question; defaults to "Are you sure?". */
    title?: string;
    /** The consequence, in the call site's own words. */
    description: React.ReactNode;
    /** The action button; defaults to "Continue". */
    confirmLabel?: string;
    cancelLabel?: string;
    /** Deletes, archives or otherwise can't simply be taken back: the red button. */
    destructive?: boolean;
};

type Pending = ConfirmOptions & { resolve: (ok: boolean) => void };

let show: ((p: Pending) => void) | null = null;

export function confirmAction(options: ConfirmOptions): Promise<boolean> {
    return new Promise((resolve) => {
        // No host mounted (a test render): fall back to the browser's confirm rather
        // than silently refusing.
        if (!show) {
            resolve(window.confirm(typeof options.description === "string" ? options.description : (options.title ?? "")));
            return;
        }
        show({ ...options, resolve });
    });
}

export function ConfirmHost() {
    const [pending, setPending] = React.useState<Pending | null>(null);

    React.useEffect(() => {
        show = (p) => setPending((prev) => {
            prev?.resolve(false); // a second ask replaces the first, which counts as cancelled
            return p;
        });
        return () => { show = null; };
    }, []);

    const settle = (ok: boolean) => {
        pending?.resolve(ok);
        setPending(null);
    };

    return (
        <AlertDialog open={pending !== null} onOpenChange={(open) => { if (!open) settle(false); }}>
            <AlertDialogContent>
                <AlertDialogHeader>
                    <AlertDialogTitle>{pending?.title ?? "Are you sure?"}</AlertDialogTitle>
                    <AlertDialogDescription>{pending?.description}</AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                    <AlertDialogCancel>{pending?.cancelLabel ?? "Cancel"}</AlertDialogCancel>
                    <AlertDialogAction
                        className={pending?.destructive ? buttonVariants({ variant: "destructive" }) : undefined}
                        onClick={() => settle(true)}
                    >
                        {pending?.confirmLabel ?? "Continue"}
                    </AlertDialogAction>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    );
}
