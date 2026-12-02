/** "Couldn't load part of this page" — one banner for every page.
 *
 * Pages read `data ?? []`, so a query that failed rendered its empty state: during a
 * backend restart a list read "No reminders yet." and the documents page "Total
 * Documents 0" (walks 2026-12-02). Rather than every page learning to tell an error from
 * nothing, the shell watches the query cache: while any query a mounted page uses is
 * in error, this says so, with Retry. A 401/403 isn't shown here: that's sign-in or
 * permission, which the page itself handles.
 */
import { startTransition, useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { apiErrorStatus } from "@/lib/api-error";

export function QueryErrorBanner() {
    const client = useQueryClient();
    // Two primitives, not one object: React skips a set to the same primitive, and the
    // cache notifies constantly while a route renders. A fresh {count, offline} object
    // on every notify re-rendered the shell each time and kept interrupting the route's
    // render, which restarted, notified again: pages sat on the route skeleton for up to
    // 76 s with the main thread pegged (walk trace 2026-12-02).
    const [count, setCount] = useState(0);
    const [offline, setOffline] = useState(false);

    useEffect(() => {
        const cache = client.getQueryCache();
        const measure = () => {
            const failed = cache.findAll({ type: "active" }).filter((q) => {
                if (q.state.status !== "error") return false;
                const status = apiErrorStatus(q.state.error);
                return status !== 401 && status !== 403 && status !== 404;
            });
            const nextOffline = failed.some((q) => {
                const s = apiErrorStatus(q.state.error);
                return s === undefined || s >= 500;
            });
            // Not urgent: a banner change must never interrupt a route's render.
            startTransition(() => {
                setCount(failed.length);
                setOffline(nextOffline);
            });
        };
        measure();
        // The cache notifies while other components render (an observer created in
        // render); setting state there is "Cannot update a component while rendering a
        // different component". Measure after the render, once per burst.
        let pending: ReturnType<typeof setTimeout> | null = null;
        const unsubscribe = cache.subscribe(() => {
            if (pending === null) pending = setTimeout(() => { pending = null; measure(); }, 0);
        });
        return () => {
            unsubscribe();
            if (pending !== null) clearTimeout(pending);
        };
    }, [client]);

    if (count === 0) return null;
    return (
        <div role="alert" className="flex items-center gap-2 border-b border-destructive/40 bg-destructive/10 px-4 py-2 text-sm">
            <AlertTriangle className="h-4 w-4 shrink-0 text-destructive" />
            <span className="flex-1">
                {offline
                    ? "Can't reach the server, so part of this page didn't load. What's shown may be incomplete."
                    : "Part of this page didn't load. What's shown may be incomplete."}
            </span>
            <Button size="sm" variant="outline" className="h-7"
                    onClick={() => void client.refetchQueries({
                        type: "active", predicate: (q) => q.state.status === "error",
                    })}>
                <RefreshCw className="mr-1 h-3.5 w-3.5" /> Retry
            </Button>
        </div>
    );
}
