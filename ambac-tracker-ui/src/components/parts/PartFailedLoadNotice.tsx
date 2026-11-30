import { Link } from "@tanstack/react-router";
import { AlertTriangle } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { listNcrsOptions } from "@/hooks/ncrs";
import { usePermissionSet } from "@/hooks/useMyPermissions";

/**
 * The failed loads this part was in, by their NCRs. A part that had already left the
 * step when its load failed gets no decision of its own, so nothing else on its page
 * leads back to the finding — and a later complaint on the serial starts here
 * (walk 2026-11-30). Read-only; hidden when there are none, or for someone who can't
 * read NCRs.
 */
export function PartFailedLoadNotice({ partId }: { partId: string }) {
    const canView = usePermissionSet().has("view_ncr");
    const { data } = useQuery({
        ...listNcrsOptions({ batch_execution__parts: [partId], limit: 10 }),
        enabled: canView,
    });
    const ncrs = canView ? (data?.results ?? []) : [];
    if (ncrs.length === 0) return null;
    return (
        <div className="space-y-1 rounded-md border border-amber-300 bg-amber-50 p-3 text-sm dark:border-amber-800 dark:bg-amber-950">
            {ncrs.map((ncr) => (
                <p key={String(ncr.id)} className="flex items-center gap-2">
                    <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600" />
                    <span>
                        In a failed load{ncr.step_name ? ` at ${ncr.step_name}` : ""} —{" "}
                        <Link to="/quality/ncrs/$ncrId" params={{ ncrId: String(ncr.id) }}
                              className="font-mono text-primary underline-offset-2 hover:underline">
                            {ncr.ncr_number}
                        </Link>
                        {ncr.state === "CLOSED" ? " (closed)" : ""}
                    </span>
                </p>
            ))}
        </div>
    );
}
