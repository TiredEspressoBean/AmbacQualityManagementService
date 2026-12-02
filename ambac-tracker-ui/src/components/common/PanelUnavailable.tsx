/** A panel whose query failed and has nothing to show. Its empty message ("Nothing
 *  ready right now") would be a false statement: with the server unreachable the home
 *  read "Can't reach the server" beside three empties (walk 2026-12-02). The page's
 *  banner says why; the query retries on its own. */
import { cn } from "@/lib/utils";

export function PanelUnavailable({ className }: { className?: string }) {
    return <p className={cn("text-sm text-muted-foreground", className)}>Couldn&rsquo;t load. Retrying&hellip;</p>;
}

/** True when a query failed with nothing (not even stale data) to show. */
export function failedEmpty(q: { isError: boolean; data: unknown }): boolean {
    return q.isError && q.data === undefined;
}
