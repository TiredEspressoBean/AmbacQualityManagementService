import { endpointFn } from "@/lib/api/endpoint-fn";
import { getCookie } from "@/lib/utils";
import { Link } from "@tanstack/react-router";
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
/**
 * Work Centers — admin surface for the routing/surface primitive that anchors
 * operator / QA / receiving / OSP work. See Documents/WORK_CENTER_DESIGN.md.
 *
 * List + inline create/edit dialog + archive. Tenants use this to model their
 * shop layout — each WC gets a `kind` (PRODUCTION / INSPECTION / RECEIVING /
 * OSP) that drives which surface a step lands on.
 */
import { useState } from "react";
import { queryOptions, useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { MapPin, MoreHorizontal, Plus, Search } from "lucide-react";

import { api } from "@/lib/api/generated";
import type { components } from "@/lib/api/generated-types";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Switch } from "@/components/ui/switch";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import {
    Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from "@/components/ui/select";
import {
    DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { StationDialog } from "@/components/stations/StationDialog";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { matchKey } from "@/lib/query-filters";
import { DataIOButtons } from "@/components/data-io-buttons";

const workCentersAdminOptions = (search: string, includeArchived = false) =>
    queryOptions({
        queryKey: ["work-centers", "admin", search, includeArchived] as const,
        queryFn: () => api.api_WorkCenters_list({
            queries: { limit: 100, ...(search ? { search } : {}), ...(includeArchived ? { include_archived: "true" } : {}) },
        }),
    });

type WorkCenter = components["schemas"]["WorkCenter"];
type Kind = "PRODUCTION" | "INSPECTION" | "RECEIVING" | "OSP";

const KIND_LABELS: Record<Kind, string> = {
    PRODUCTION: "Production",
    INSPECTION: "Inspection",
    RECEIVING: "Receiving",
    OSP: "OSP",
};
const KIND_TONE: Record<Kind, string> = {
    PRODUCTION: "bg-blue-100 text-blue-700 dark:bg-blue-900 dark:text-blue-200",
    INSPECTION: "bg-purple-100 text-purple-700 dark:bg-purple-900 dark:text-purple-200",
    RECEIVING: "bg-amber-100 text-amber-700 dark:bg-amber-900 dark:text-amber-200",
    OSP: "bg-teal-100 text-teal-700 dark:bg-teal-900 dark:text-teal-200",
};

type DraftState = {
    open: boolean;
    editing: WorkCenter | null;
    code: string;
    name: string;
    kind: Kind;
    description: string;
    isConstraint: boolean;
    isCritical: boolean;
};

const EMPTY_DRAFT: DraftState = {
    open: false, editing: null, code: "", name: "", kind: "PRODUCTION", description: "",
    isConstraint: false, isCritical: false,
};

export default function WorkCentersPage() {
    const qc = useQueryClient();
    const [search, setSearch] = useState("");
    const [draft, setDraft] = useState<DraftState>(EMPTY_DRAFT);
    const [detail, setDetail] = useState<WorkCenter | null>(null);
    const [showArchived, setShowArchived] = useState(false);
    const [historyFor, setHistoryFor] = useState<WorkCenter | null>(null);
    // Work centers are routing master data (authoring tier). Everyone can view;
    // create/edit/archive render only for holders of the WC authoring perms.
    const { has } = usePermissionSet();
    const canCreate = has("add_workcenter");
    const canEdit = has("change_workcenter");

    const { data: page, isLoading } = useQuery(workCentersAdminOptions(search, showArchived));
    const rows: WorkCenter[] = page?.results ?? [];

    const createMut = useMutation({
        mutationFn: (payload: { code: string; name: string; kind: Kind; description: string; is_constraint: boolean; is_critical: boolean }) =>
            api.api_WorkCenters_create(payload),
        onSuccess: () => {
            qc.invalidateQueries(matchKey(["work-centers"]));
            toast.success("Work center created.");
            setDraft(EMPTY_DRAFT);
        },
        onError: (e: unknown) => toast.error(`Couldn't create: ${(e as Error).message}`),
    });
    const updateMut = useMutation({
        // The body is the PATCH shape (every field optional) rather than a
        // hand-listed full record: the caller deliberately sends only the fields
        // that changed, and the full-record type is what forced the cast there.
        mutationFn: ({ id, ...payload }: { id: string } & Parameters<typeof api.api_WorkCenters_partial_update>[0]) =>
            api.api_WorkCenters_partial_update(payload, { params: { id } }),
        onSuccess: () => {
            qc.invalidateQueries(matchKey(["work-centers"]));
            toast.success("Work center updated.");
            setDraft(EMPTY_DRAFT);
        },
        onError: (e: unknown) => toast.error(`Couldn't update: ${(e as Error).message}`),
    });
    const archiveMut = useMutation({
        mutationFn: (id: string) =>
            api.api_WorkCenters_partial_update({ archived: true }, { params: { id } }),
        onSuccess: () => {
            qc.invalidateQueries(matchKey(["work-centers"]));
            toast.success("Archived.");
        },
        onError: (e: unknown) => toast.error(`Couldn't archive: ${(e as Error).message}`),
    });
    const restoreMut = useMutation({
        // An archived row is hidden from the detail route unless asked for.
        mutationFn: (id: string) =>
            // The typed client doesn't declare the flag on detail routes; the API reads it.
            (endpointFn("WorkCenters", "partial_update") as (d: unknown, c: unknown) => Promise<unknown>)(
                { archived: false },
                { params: { id }, queries: { include_archived: "true" }, headers: { "X-CSRFToken": getCookie("csrftoken") } },
            ),
        onSuccess: () => {
            qc.invalidateQueries(matchKey(["work-centers"]));
            toast.success("Restored.");
        },
        onError: (e: unknown) => toast.error(`Couldn't restore: ${(e as Error).message}`),
    });

    const openCreate = () => setDraft({ ...EMPTY_DRAFT, open: true });
    const openEdit = (wc: WorkCenter) => setDraft({
        open: true, editing: wc,
        code: wc.code, name: wc.name,
        // `kind` is optional in the schema, so the PRODUCTION fallback stays —
        // but it no longer needs a cast to reach it.
        kind: wc.kind ?? "PRODUCTION",
        description: wc.description ?? "",
        isConstraint: !!wc.is_constraint,
        isCritical: !!wc.is_critical,
    });

    const submit = () => {
        const payload = {
            code: draft.code.trim(), name: draft.name.trim(),
            kind: draft.kind, description: draft.description.trim(),
            is_constraint: draft.isConstraint,
            is_critical: draft.isCritical,
        };
        if (!payload.code || !payload.name) {
            toast.error("Code and name are required.");
            return;
        }
        if (draft.editing) {
            // Send only what actually changed. The backend now compares values too
            // (`apply_versioned_update` routes on changed fields, not present ones), so
            // this is no longer load-bearing for version correctness — it just keeps
            // the payload honest about what the user touched.
            // Indexed read of a known-key payload against the saved row. The
            // keys of `payload` are all WorkCenter fields, so this is a plain
            // lookup rather than a reinterpretation of the object.
            const e: Partial<Record<keyof typeof payload, unknown>> = draft.editing;
            const changed = Object.fromEntries(
                Object.entries(payload).filter(([k, v]) => v !== (
                    e[k as keyof typeof payload] ?? (typeof v === "boolean" ? false : ""))),
            );
            if (Object.keys(changed).length === 0) {
                setDraft(EMPTY_DRAFT);
                return;
            }
            updateMut.mutate({ id: draft.editing.id, ...changed });
        } else createMut.mutate(payload);
    };

    return (
        <div className="mx-auto max-w-6xl space-y-4 p-4">
            <Link to="/admin/data-management"className="text-sm text-muted-foreground hover:text-foreground hover:underline">
                Data Management
            </Link>
            <div className="flex items-center gap-3">
                <h1 className="flex min-w-0 flex-1 items-center gap-2 truncate text-2xl font-semibold tracking-tight">
                    <MapPin className="h-6 w-6 text-muted-foreground" /> Work Centers
                </h1>
                <div className="relative w-64">
                    <Search className="absolute left-2 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                    <Input
                        className="pl-8"
                        placeholder="Search name or code…"
                        value={search}
                        onChange={(e) => setSearch(e.target.value)}
                    />
                </div>
                <div className="flex items-center gap-2">
                    <Switch id="wc-show-archived" checked={showArchived} onCheckedChange={setShowArchived} />
                    <Label htmlFor="wc-show-archived" className="text-sm font-normal">Show archived</Label>
                </div>
                <DataIOButtons
                    endpoint="WorkCenters"
                    displayName="Work Centers"
                    invalidateKeys={[["work-centers"]]}
                    {...(search ? { queryParams: { search } } : {})}
                    allowImport={canCreate}
                />
                {canCreate && (
                    <Button onClick={openCreate}>
                        <Plus className="mr-1 h-4 w-4" /> New work center
                    </Button>
                )}
            </div>

            <p className="text-sm text-muted-foreground">
                Work centers are how steps and users route to the right surface. Each work center's{" "}
                <b className="text-foreground">kind</b> determines whether its work appears on the operator
                queue, the QA inbox, the receiving inbox, or the OSP dispatch.
            </p>

            <div className="overflow-hidden rounded-md border">
                <table className="w-full text-sm">
                    <thead className="bg-muted/50 text-left text-xs uppercase tracking-wide text-muted-foreground">
                        <tr>
                            <th className="px-3 py-2">Code</th>
                            <th className="px-3 py-2">Name</th>
                            <th className="px-3 py-2">Kind</th>
                            <th className="px-3 py-2 text-right">Steps</th>
                            <th className="px-3 py-2 text-right">Equipment</th>
                            <th className="px-3 py-2 text-right">People</th>
                            <th className="px-3 py-2">Description</th>
                            <th className="w-10 px-3 py-2"></th>
                        </tr>
                    </thead>
                    <tbody>
                        {isLoading && (
                            <tr><td colSpan={8} className="px-3 py-6 text-center text-muted-foreground">Loading…</td></tr>
                        )}
                        {!isLoading && rows.length === 0 && (
                            <tr><td colSpan={8} className="px-3 py-6 text-center text-muted-foreground">
                                No work centers yet. Click "New work center" to add one.
                            </td></tr>
                        )}
                        {rows.map((wc) => {
                            // Every field this row reads is on WorkCenter now; the
                            // widened alias it used to be cast to is gone.
                            const w = wc;
                            const kind = w.kind ?? "PRODUCTION";
                            const archived = w.archived;
                            const num = (n: number | undefined) =>
                                (n ?? 0) > 0
                                    ? <span className="tabular-nums">{n}</span>
                                    : <span className="tabular-nums text-muted-foreground">—</span>;
                            return (
                                <tr
                                    key={wc.id}
                                    className={`cursor-pointer border-t hover:bg-muted/30 ${archived ? "opacity-50" : ""}`}
                                    onClick={() => setDetail(wc)}
                                >
                                    <td className="px-3 py-2 font-mono text-xs">{wc.code}</td>
                                    <td className="px-3 py-2 font-medium">
                                        {wc.name}
                                        {archived && <Badge variant="outline" className="ml-2 text-[10px]">Archived</Badge>}
                                        {w.is_constraint && (
                                            <Badge
                                                variant="outline"
                                                className="ml-2 border-amber-500/50 text-[10px] text-amber-700 dark:text-amber-400"
                                                title="Paces order release under the bottleneck policy"
                                            >
                                                Bottleneck
                                            </Badge>
                                        )}
                                        {w.is_critical && (
                                            <Badge
                                                variant="outline"
                                                className="ml-2 text-[10px] text-muted-foreground"
                                                title="Kept in the capacity heatmap's critical-resources view"
                                            >
                                                Watched
                                            </Badge>
                                        )}
                                    </td>
                                    <td className="px-3 py-2">
                                        <Badge className={KIND_TONE[kind]}>{KIND_LABELS[kind]}</Badge>
                                    </td>
                                    <td className="px-3 py-2 text-right">{num(w.step_count)}</td>
                                    <td className="px-3 py-2 text-right">{num(w.equipment?.length)}</td>
                                    <td className="px-3 py-2 text-right">{num(w.member_count)}</td>
                                    <td className="max-w-64 truncate px-3 py-2 text-muted-foreground">{wc.description || "—"}</td>
                                    <td className="px-3 py-2" onClick={(e) => e.stopPropagation()}>
                                        <DropdownMenu>
                                            <DropdownMenuTrigger asChild>
                                                <Button variant="ghost" size="icon" className="h-8 w-8">
                                                    <MoreHorizontal className="h-4 w-4" />
                                                </Button>
                                            </DropdownMenuTrigger>
                                            <DropdownMenuContent align="end">
                                                <DropdownMenuItem onClick={() => setDetail(wc)}>
                                                    {canEdit ? "Manage station" : "View station"}
                                                </DropdownMenuItem>
                                                {canEdit && (
                                                    <DropdownMenuItem onClick={() => openEdit(wc)}>Edit</DropdownMenuItem>
                                                )}
                                                <DropdownMenuItem onClick={() => setHistoryFor(wc)}>History</DropdownMenuItem>
                                                {canEdit && !archived && (
                                                    <DropdownMenuItem
                                                        className="text-destructive"
                                                        onClick={() => archiveMut.mutate(wc.id)}
                                                    >
                                                        Archive
                                                    </DropdownMenuItem>
                                                )}
                                                {canEdit && archived && (
                                                    <DropdownMenuItem onClick={() => restoreMut.mutate(wc.id)}>Restore</DropdownMenuItem>
                                                )}
                                            </DropdownMenuContent>
                                        </DropdownMenu>
                                    </td>
                                </tr>
                            );
                        })}
                    </tbody>
                </table>
            </div>

            <StationDialog
                station={detail}
                open={detail != null}
                onOpenChange={(v) => !v && setDetail(null)}
            />

            <Dialog open={!!historyFor} onOpenChange={(v) => !v && setHistoryFor(null)}>
                <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-2xl">
                    <DialogHeader>
                        <DialogTitle>{historyFor?.name}</DialogTitle>
                        <DialogDescription>Every change to this work center.</DialogDescription>
                    </DialogHeader>
                    {historyFor && <RecordHistoryCard endpoint="WorkCenters" id={historyFor.id} model="workcenter" />}
                </DialogContent>
            </Dialog>

            <Dialog open={draft.open} onOpenChange={(v) => !v && setDraft(EMPTY_DRAFT)}>
                <DialogContent className="sm:max-w-md">
                    <DialogHeader>
                        <DialogTitle>{draft.editing ? "Edit work center" : "New work center"}</DialogTitle>
                        <DialogDescription>
                            Give it a short code (used in step-editor pickers) and pick the kind of work
                            it does — that's what routes work to the right surface.
                        </DialogDescription>
                    </DialogHeader>
                    <div className="space-y-3">
                        <div className="grid grid-cols-3 gap-3">
                            <div className="space-y-1.5">
                                <Label htmlFor="wc-code">Code</Label>
                                <Input id="wc-code" value={draft.code}
                                    onChange={(e) => setDraft({ ...draft, code: e.target.value })}
                                    placeholder="PROD-01" />
                            </div>
                            <div className="col-span-2 space-y-1.5">
                                <Label htmlFor="wc-name">Name</Label>
                                <Input id="wc-name" value={draft.name}
                                    onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                                    placeholder="Production Floor" />
                            </div>
                        </div>
                        <div className="space-y-1.5">
                            <Label htmlFor="wc-kind">Kind</Label>
                            <Select
                                value={draft.kind}
                                onValueChange={(v) => setDraft({ ...draft, kind: v as Kind })}
                            >
                                <SelectTrigger id="wc-kind"><SelectValue /></SelectTrigger>
                                <SelectContent>
                                    <SelectItem value="PRODUCTION">Production — the operator queue</SelectItem>
                                    <SelectItem value="INSPECTION">Inspection — the QA inbox</SelectItem>
                                    <SelectItem value="RECEIVING">Receiving — the receiving inbox</SelectItem>
                                    <SelectItem value="OSP">OSP — outside processing dispatch</SelectItem>
                                </SelectContent>
                            </Select>
                        </div>
                        <div className="space-y-1.5">
                            <Label htmlFor="wc-desc">Description</Label>
                            <Textarea id="wc-desc" value={draft.description} rows={2}
                                onChange={(e) => setDraft({ ...draft, description: e.target.value })}
                                placeholder="Optional context — what happens here, who works here…" />
                        </div>
                        {/* Only consulted when the tenant's release policy is
                            "pace to the bottleneck" — a planner judgement about which
                            station governs output, not a property of the equipment. */}
                        <div className="flex items-start justify-between gap-3 rounded-md border p-3">
                            <div className="space-y-0.5">
                                <Label htmlFor="wc-constraint">This station is our bottleneck</Label>
                                <p className="text-[11px] text-muted-foreground">
                                    Paces order release when scheduling is set to “pace to the
                                    bottleneck”. Mark the station that genuinely governs how much
                                    the plant can produce — marking several, or the wrong one,
                                    releases work the shop can’t absorb.
                                </p>
                            </div>
                            <Switch
                                id="wc-constraint"
                                checked={draft.isConstraint}
                                onCheckedChange={(v) => setDraft({ ...draft, isConstraint: v })}
                            />
                        </div>
                        {/* Deliberately separate from the bottleneck flag above. That one
                            changes what the scheduler releases; this one only changes what
                            the capacity heatmap shows. Folding them together would mean a
                            planner can't watch a station without pacing release to it. */}
                        <div className="flex items-start justify-between gap-3 rounded-md border p-3">
                            <div className="space-y-0.5">
                                <Label htmlFor="wc-critical">Watch on the capacity plan</Label>
                                <p className="text-[11px] text-muted-foreground">
                                    Keeps this station in the “critical resources only” view of the
                                    rough-cut capacity heatmap. Flag the handful whose load you’d
                                    actually act on — it changes what you see, never the numbers.
                                </p>
                            </div>
                            <Switch
                                id="wc-critical"
                                checked={draft.isCritical}
                                onCheckedChange={(v) => setDraft({ ...draft, isCritical: v })}
                            />
                        </div>
                    </div>
                    <DialogFooter>
                        <Button variant="ghost" onClick={() => setDraft(EMPTY_DRAFT)}>Cancel</Button>
                        <Button
                            onClick={submit}
                            disabled={createMut.isPending || updateMut.isPending}
                        >
                            {draft.editing ? "Save" : "Create"}
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>
        </div>
    );
}
