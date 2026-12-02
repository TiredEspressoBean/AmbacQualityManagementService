/** A detail page's record didn't load: "not found" only when the server said 404;
 *  anything else (a server error, no connection) is "couldn't load", with Retry. A lot
 *  read "Lot not found." during a backend restart (walk 2026-12-02). */
import { Button } from "@/components/ui/button";
import { apiErrorStatus } from "@/lib/api-error";

export function LoadFailed({ what, error, onRetry }: {
    /** What the page shows, e.g. "lot", "rule". */
    what: string;
    error: unknown;
    onRetry: () => void;
}) {
    const status = apiErrorStatus(error);
    if (status === 404 || (error == null)) {
        return <p className="p-6 text-sm text-muted-foreground">This {what} wasn't found.</p>;
    }
    return (
        <div className="flex items-center gap-3 p-6 text-sm">
            <span className="text-destructive">
                Couldn't load this {what}{status === undefined || status >= 500 ? ": the server can't be reached." : "."}
            </span>
            <Button size="sm" variant="outline" onClick={onRetry}>Retry</Button>
        </div>
    );
}
