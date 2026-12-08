/**
 * History of one record on its edit page: each revision, what changed from the one
 * before it, who made it and when — plus in-place changes (archiving, a setting that
 * doesn't version) and deletes.
 *
 * A revision is its own row, so the record's audit trail is spread across the ids in
 * its version chain. The chain comes from `version-history`; each revision's audit
 * entries are read, and a revision's changes are its created values against the
 * values the previous revision ended with.
 */
import { HOLD_LABELS } from "@/components/receiving/lotStatus";
import { getStatusLabel } from "@/components/ui/status-badge";
import { useMemo, useState } from "react";
import { queryOptions, useQueries, useQuery } from "@tanstack/react-query";
import { formatDistanceToNowStrict } from "date-fns";

import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { auditLogOptions } from "@/hooks/useRetrieveAuditLogEntries";
import { locationSummaryOptions } from "@/hooks/useLocations";
import { useContentTypeMapping } from "@/hooks/useContentTypes";
import { api } from "@/lib/api/generated";
import { endpointFn } from "@/lib/api/endpoint-fn";
import { CorrectionReasons } from "@/components/audit/CorrectionReasons";
import { formatDateTime } from "@/lib/date-only";
import { fieldLabel } from "@/lib/field-label";
import type { components } from "@/lib/api/generated-types";

type Version = components["schemas"]["VersionSummary"];
type Entry = components["schemas"]["AuditLog"];

const IGNORED = new Set([
    "id", "created_at", "updated_at", "modified_at", "created_by", "version", "previous_version",
    "is_current_version", "identity_id", "identity", "tenant",
]);
const MAX_VERSIONS = 12;

/** auditlog writes "None" for null; blank and null read the same. */
const norm = (v: unknown) => (v === "None" || v === undefined || v === "" ? null : v);
/** Relation managers are logged as their repr, which says nothing. */
const meaningless = (v: unknown) => typeof v === "string" && v.startsWith("<");
const ISO_DATETIME = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}/;
const show = (v: unknown) => {
    const n = norm(v);
    if (n === null || n === "") return "—";
    const s = String(n);
    // auditlog stores a datetime as "2026-12-02 15:22:14.635056" (UTC): no zone means UTC.
    // One with an offset keeps it — "-04:00" too, which read as no zone and broke the date.
    if (ISO_DATETIME.test(s)) return formatDateTime(s.replace(" ", "T") + (/([zZ]|[+-]\d{2}:?\d{2})$/.test(s) ? "" : "Z"));
    return s.length > 40 ? `${s.slice(0, 40)}…` : s;
};
/** A field whose stored value is a code reads as its label (a lot's holds); a storage
 *  location's id reads as its name (a move showed a raw UUID — walk 2026-10-22). */
const showField = (field: string, v: unknown, locationNames?: Map<string, string>,
                   partNames?: Map<string, string>) => {
    const n = norm(v);
    // A work order closed by a unit's ending names the unit by its serial (a core's is its
    // core number), not its id (walk 2026-12-01).
    if (n !== null && field === "auto_closed_by" && partNames?.has(String(n))) {
        return partNames.get(String(n))!;
    }
    if (n !== null && (field === "hold_reason" || field === "hold_reasons")) {
        const codes = String(n).match(/[A-Z][A-Z_]+/g) ?? [];
        if (codes.length) return codes.map((c) => HOLD_LABELS[c] ?? c).join(", ");
    }
    // A part's status reads as its label, not its code (walk 2026-11-30).
    if (n !== null && field === "part_status") return getStatusLabel(String(n));
    if (n !== null && field === "location" && locationNames?.has(String(n))) {
        return locationNames.get(String(n))!;
    }
    return show(v);
};

/** `shown`: the server's words for the change (audit_display: names for ids, labels for
 *  choices, the plant's clock for times) — a History read "Released by: 1922" and
 *  "Workorder status: PENDING" (walk 2026-12-02). */
type Change = { field: string; from: unknown; to: unknown; shown?: { old: string | null; new: string | null } };
type Event = {
    key: string; at: string; who: string; kind: "created" | "revision" | "changed" | "deleted";
    version: number; changes: Change[]; reason?: string | null;
    /** The revision before this one left no audit record, so what changed is unknown. */
    unknownBase?: boolean;
};

function pairs(entry: Entry): [string, unknown, unknown][] {
    const raw = entry.changes;
    if (!raw || typeof raw !== "object") return [];
    return Object.entries(raw as Record<string, unknown>)
        .filter(([f, v]) => !IGNORED.has(f) && Array.isArray(v) && v.length === 2)
        .map(([f, v]) => [f, norm((v as unknown[])[0]), norm((v as unknown[])[1])] as [string, unknown, unknown])
        .filter(([, from, to]) => !meaningless(from) && !meaningless(to));
}

/** A versioned row's revision chain, oldest first. */
const versionHistoryOptions = (endpoint: string, id: string) =>
    queryOptions({
        queryKey: ["record-history", endpoint, id] as const,
        queryFn: () => (endpointFn(endpoint, "version_history_list") as (c: unknown) => Promise<Version[]>)({ params: { id } }),
    });

export function RecordHistoryCard({ endpoint, id, model }: {
    /** Route under /api/ (e.g. "Equipment"). */
    endpoint: string;
    id: string;
    /** Content-type model name (e.g. "equipments"). */
    model: string;
}) {
    const { data: versionsData } = useQuery({
        ...versionHistoryOptions(endpoint, id),
        enabled: typeof endpointFn(endpoint, "version_history_list") === "function",
    });
    const versions: Pick<Version, "id" | "version" | "change_description">[] = useMemo(
        () => (versionsData ?? [{ id, version: 1, change_description: null }]).slice(-MAX_VERSIONS),
        [versionsData, id],
    );

    // Events whose full change list is shown ("+N more" clicked).
    const [expanded, setExpanded] = useState<Set<number>>(() => new Set());
    const { getContentTypeId } = useContentTypeMapping();
    const contentType = getContentTypeId(model);
    const { data: locations } = useQuery(locationSummaryOptions());
    const locationNames = useMemo(
        () => new Map((locations ?? []).map((l) => [String(l.id), l.path || l.name])),
        [locations],
    );
    const entriesByVersion = useQueries({
        queries: versions.map((v) => ({
            ...auditLogOptions({ content_type: contentType, object_pk: String(v.id), ordering: "timestamp", limit: 100 }),
            enabled: contentType !== undefined,
            // A change made on this page must appear without a reload — a cached empty
            // trail read "No recorded changes" after an edit (Administrator walk).
            staleTime: 0,
            refetchOnMount: "always" as const,
        })),
        combine: (results) => results.map((r) => r.data?.results ?? []),
    });

    const events = useMemo(() => {
        const out: Event[] = [];
        let previousEnd = new Map<string, unknown>();
        versions.forEach((v, i) => {
            const entries = entriesByVersion[i] ?? [];
            const values = new Map<string, unknown>();
            for (const e of entries) {
                const who = e.actor_info?.full_name || e.actor_info?.username || "System";
                const ps = pairs(e);
                if (e.action === 0) {
                    ps.forEach(([f, , to]) => values.set(f, to));
                    const unknownBase = i > 0 && previousEnd.size === 0;
                    const changes = i === 0 || unknownBase
                        ? []
                        : ps.filter(([f, , to]) => previousEnd.has(f) && String(previousEnd.get(f)) !== String(to))
                            .map(([f, , to]) => ({ field: f, from: previousEnd.get(f), to }));
                    out.push({
                        key: `${e.id}`, at: e.timestamp, who, version: v.version,
                        kind: i === 0 ? "created" : "revision", changes, reason: v.change_description, unknownBase,
                    });
                } else if (e.action === 1) {
                    ps.forEach(([f, , to]) => values.set(f, to));
                    const shown = new Map((e.changes_display ?? []).map((c) => [c.field, c]));
                    const changes = ps.filter(([, from, to]) => String(from) !== String(to))
                        .map(([f, from, to]) => {
                            const d = shown.get(f.replace(/_/g, " "));
                            return { field: f, from, to, shown: d ? { old: d.old ?? null, new: d.new ?? null } : undefined };
                        });
                    if (changes.length) out.push({ key: `${e.id}`, at: e.timestamp, who, version: v.version, kind: "changed", changes });
                } else if (e.action === 2) {
                    out.push({ key: `${e.id}`, at: e.timestamp, who, version: v.version, kind: "deleted", changes: [] });
                }
            }
            previousEnd = values;
        });
        return out.reverse();
    }, [versions, entriesByVersion]);

    // The units an order's history names (auto_closed_by), read as their serials.
    const partIds = useMemo(() => {
        const ids = events.flatMap((ev) => ev.changes
            .filter((c) => c.field === "auto_closed_by")
            .flatMap((c) => [norm(c.from), norm(c.to)])
            .filter((v): v is string => typeof v === "string" && v !== ""));
        return [...new Set(ids)];
    }, [events]);
    const partQueries = useQueries({
        queries: partIds.map((pid) => ({
            queryKey: ["parts", "detail", pid] as const,
            queryFn: () => api.api_Parts_retrieve({ params: { id: pid } }),
            staleTime: 5 * 60_000,
        })),
    });
    const partNames = new Map(partQueries.flatMap((q, i) =>
        q.data ? [[partIds[i], q.data.ERP_id] as const] : []));

    const label: Record<Event["kind"], string> = {
        created: "Created", revision: "New revision", changed: "Changed", deleted: "Deleted",
    };

    return (
        <Card>
            <CardHeader>
                <CardTitle className="text-lg">History</CardTitle>
                <CardDescription>
                    {versionsData && versionsData.length > 1
                        ? `${versionsData.length} revisions. Each keeps what it said when it was in force.`
                        : "Every change to this record, newest first."}
                </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
                <CorrectionReasons contentType={contentType} objectId={id} />
                {events.length === 0 ? (
                    <p className="text-sm text-muted-foreground">No recorded changes.</p>
                ) : (
                    <ol className="divide-y">
                        {events.map((ev, evIdx) => (
                            <li key={ev.key} className="flex gap-3 py-3 first:pt-0 last:pb-0">
                                <div className="w-28 shrink-0 space-y-1">
                                    {/* Sentence case, not CSS caps: "CREATED" read as a raw code. */}
                                    <div className="text-xs font-medium text-muted-foreground">{label[ev.kind]}</div>
                                    {versionsData && versionsData.length > 1 && (
                                        <Badge variant="outline" className="tabular-nums">rev {ev.version}</Badge>
                                    )}
                                </div>
                                <div className="min-w-0 flex-1 space-y-1 text-sm">
                                    <div className="text-xs text-muted-foreground">
                                        {ev.who} · <span title={formatDateTime(ev.at)}>{formatDistanceToNowStrict(new Date(ev.at), { addSuffix: true })}</span>
                                    </div>
                                    {ev.reason && <div className="italic">“{ev.reason}”</div>}
                                    {ev.unknownBase && (
                                        <div className="text-xs text-muted-foreground">
                                            The revision before this one predates the audit trail, so what changed isn't known.
                                        </div>
                                    )}
                                    {(expanded.has(evIdx) ? ev.changes : ev.changes.slice(0, 6)).map((c) => (
                                        <div key={c.field} className="flex flex-wrap gap-1">
                                            <span className="font-medium">{fieldLabel(c.field)}:</span>
                                            <span className="text-muted-foreground line-through">{c.shown ? (c.shown.old ?? "—") : showField(c.field, c.from, locationNames, partNames)}</span>
                                            <span className="text-muted-foreground">→</span>
                                            <span>{c.shown ? (c.shown.new ?? "—") : showField(c.field, c.to, locationNames, partNames)}</span>
                                        </div>
                                    ))}
                                    {/* A way to see the rest: "+N more" was text only. */}
                                    {ev.changes.length > 6 && !expanded.has(evIdx) && (
                                        <button type="button" className="link text-xs"
                                                onClick={() => setExpanded((s) => new Set(s).add(evIdx))}>
                                            +{ev.changes.length - 6} more
                                        </button>
                                    )}
                                </div>
                            </li>
                        ))}
                    </ol>
                )}
            </CardContent>
        </Card>
    );
}
