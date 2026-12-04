import { useEffect, useState } from "react";
import { useRetrieveAuditLogEntries } from "@/hooks/useRetrieveAuditLogEntries";
import { useRetrieveContentTypes } from "@/hooks/useRetrieveContentTypes";
import { formatDistanceToNow } from "date-fns";
import { formatDateTime } from "@/lib/date-only";
import { fieldLabel } from "@/lib/field-label";
import { CorrectionReasons } from "@/components/audit/CorrectionReasons";

type Props = {
    objectId: string | number;
    modelType: string;
};

const AuditTrailComponent: React.FC<Props> = ({ objectId, modelType }) => {
    const { data: contentTypesRaw } = useRetrieveContentTypes({});

    // Normalize content types (handles both array and paginated formats)
    const contentTypes = Array.isArray(contentTypesRaw) ? contentTypesRaw : [];

    const contentTypeId = resolveContentTypeId(contentTypes, modelType);
    const typesLoaded = contentTypes.length > 0;
    const unresolved = typesLoaded && contentTypeId === undefined;
    useEffect(() => {
        // Loud in development: an unplaceable model is a config gap, not a quiet record.
        if (unresolved && import.meta.env.DEV) {
            console.warn(`AuditTrail: no content type for modelType "${modelType}" — add it to CONTENT_TYPE_ALIASES.`);
        }
    }, [unresolved, modelType]);

    const { data, isLoading, error } = useRetrieveAuditLogEntries({
        object_pk: String(objectId),
        content_type: contentTypeId,
        limit: 5,
        ordering: "-timestamp",
    }, undefined, {
        enabled: !!contentTypeId && !!objectId,
    });

    // A model the lookup can't place must say so — it used to fall through to "No
    // audit history", indistinguishable from a record that genuinely has none.
    if (unresolved)
        return <p className="text-sm text-muted-foreground">Activity history isn&rsquo;t available for this kind of record.</p>;
    if (isLoading)
        return <p className="text-sm text-muted-foreground">Loading audit log...</p>;
    if (error)
        return <p className="text-sm text-destructive">Failed to load audit log.</p>;

    const entries = data?.results ?? [];
    const corrections = <CorrectionReasons contentType={contentTypeId} objectId={String(objectId)} />;

    if (entries.length === 0) {
        return (
            <div className="space-y-4">
                {corrections}
                <p className="text-sm text-muted-foreground">No audit history.</p>
            </div>
        );
    }

    return (
        <div className="space-y-6">
            {corrections}
            {entries.map((entry, index) => (
                <div key={entry.id} className="relative">
                    {/* Timeline indicator */}
                    <div className="flex items-start gap-4">
                        <div className="flex flex-col items-center">
                            <div className={`w-3 h-3 rounded-full border-2 ${
                                // Theme tokens, not palette pastels: they were pale pills in dark.
                                entry.action === 0 ? 'bg-success/15 border-success' :
                                entry.action === 1 ? 'bg-primary/15 border-primary' :
                                entry.action === 3 ? 'bg-muted border-muted-foreground/40' :
                                'bg-destructive/15 border-destructive'
                            }`} />
                            {index < entries.length - 1 && (
                                <div className="w-px h-8 bg-border mt-2" />
                            )}
                        </div>
                        
                        {/* Content */}
                        <div className="flex-1 min-w-0 pb-4">
                            <div className="flex items-start justify-between gap-2 mb-1">
                                <div className="flex items-center gap-2">
                                    <span className={`inline-flex items-center px-2 py-1 rounded-full text-xs font-medium ${
                                        entry.action === 0 ? 'bg-success/15 text-success' :
                                        entry.action === 1 ? 'bg-primary/10 text-foreground' :
                                        entry.action === 3 ? 'bg-muted text-muted-foreground' :
                                        'bg-destructive/15 text-destructive'
                                    }`}>
                                        {/* An access reads as what was done ("Viewed"), by whom
                                            beside it; it was "Unknown" with the raw payload. */}
                                        {entry.action === 3
                                            ? (entry.changes_display?.[0]?.new ?? "Accessed")
                                            : actionLabel(entry.action)}
                                    </span>
                                    <span className="text-sm font-medium text-foreground">
                                        {actorName(entry.actor_info) ?? (entry.actor != null ? `User ${entry.actor}` : "System")}
                                    </span>
                                </div>
                                {/* The absolute time is the record; the relative one is a convenience. */}
                                <span className="text-right text-xs text-muted-foreground whitespace-nowrap tabular-nums">
                                    {formatDateTime(entry.timestamp)}
                                    <span className="block">{formatDistanceToNow(new Date(entry.timestamp), { addSuffix: true })}</span>
                                </span>
                            </div>
                            
                            <div className="text-sm text-muted-foreground mt-2">
                                {/* changes_display names foreign keys ("Released By: Jennifer Walsh",
                                    not 187) and drops empty values; built server-side. */}
                                {entry.action !== 3 && renderChanges(entry.changes_display ?? [], entry.action)}
                            </div>
                        </div>
                    </div>
                </div>
            ))}
        </div>
    );
};

/** Detail-page model names that aren't their Django model's name. */
const CONTENT_TYPE_ALIASES: Record<string, string> = {
    customers: "user",          // the Customers view lists User rows
    users: "user",
    errortypes: "qualityerrorslist",
    trackerorders: "orders",
};

/**
 * The content type for a detail page's modelType. Content types are the lowercased
 * class name (`workorder`), while page configs are often plural (`workorders`), so an
 * exact match silently missed nine pages. Tries the alias, the name as given, then
 * the name without its plural "s".
 */
function resolveContentTypeId(types: { model?: string; id?: number }[], modelType: string): number | undefined {
    const want = modelType.toLowerCase();
    const candidates = [CONTENT_TYPE_ALIASES[want], want, want.endsWith("s") ? want.slice(0, -1) : undefined]
        .filter((c): c is string => !!c);
    for (const c of candidates) {
        const hit = types.find((t) => t.model?.toLowerCase() === c);
        if (hit?.id !== undefined) return hit.id;
    }
    return undefined;
}

/** A person's name, not their numeric id: "Maria Santos", else the username. */
function actorName(info: { first_name?: string | null; last_name?: string | null; username?: string } | null | undefined): string | null {
    if (!info) return null;
    const full = [info.first_name, info.last_name].filter(Boolean).join(" ").trim();
    return full || info.username || null;
}

function actionLabel(action: number): string {
    switch (action) {
        case 0:
            return "Created";
        case 1:
            return "Updated";
        case 2:
            return "Deleted";
        default:
            return "Unknown";
    }
}

/** One entry's changes in words, from the API's changes_display (foreign keys named,
 *  empty values dropped): a record's history and the audit log both render it. */
export function renderChanges(
    changes: { field: string; old?: string | null; new?: string | null }[],
    action: number
): React.ReactNode {
    return <ChangeList changes={changes} action={action} />;
}

/** A create lists the first few fields set, with "+N more" to show the rest (it
 *  stopped at three with no way to see the others); an update lists every change. */
function ChangeList({ changes, action }: {
    changes: { field: string; old?: string | null; new?: string | null }[];
    action: number;
}) {
    const [expanded, setExpanded] = useState(false);
    const capped = action === 0 && !expanded;
    const shown = capped ? changes.slice(0, 3) : changes;
    if (shown.length === 0) {
        return <span className="italic text-muted-foreground">No significant changes</span>;
    }
    return (
        <>
            <ul className="space-y-0.5 list-disc list-inside">
                {shown.map((c) => (
                    <li key={c.field}>
                        <span className="font-medium">{fieldLabel(c.field)}:</span>{" "}
                        <span className="text-muted-foreground">
                            {action === 0 || c.old == null ? (c.new ?? "—") : `${c.old} → ${c.new ?? "—"}`}
                        </span>
                    </li>
                ))}
            </ul>
            {capped && changes.length > 3 && (
                <button type="button" className="link mt-1 text-xs" onClick={() => setExpanded(true)}>
                    +{changes.length - 3} more
                </button>
            )}
        </>
    );
}


export default AuditTrailComponent;
