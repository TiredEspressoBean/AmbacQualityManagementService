import { endpointFn } from "@/lib/api/endpoint-fn";
import { useState } from "react";
import { Link } from "@tanstack/react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Plus, Trash2, ChevronUp, ChevronDown, Loader2, Pencil, History, Archive, ArchiveRestore } from "lucide-react";
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Badge } from "@/components/ui/badge";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { toast } from "sonner";
import { api } from "@/lib/api/generated";
import { getCookie } from "@/lib/utils";
import { useListMilestoneTemplates } from "@/hooks/useListMilestoneTemplates";
import { matchKey } from "@/lib/query-filters";

type Milestone = {
    id: string;
    name: string;
    customer_display_name: string;
    display_name: string;
    display_order: number;
    description: string;
    is_active: boolean;
    template: string;
};

type MilestoneTemplate = {
    id: string;
    name: string;
    description: string;
    is_default: boolean;
    archived?: boolean;
    milestones: Milestone[];
};

/** Create or rename a template: its name, description, and whether new orders get it. */
function TemplateDialog({ template, open, onOpenChange }: {
    template: MilestoneTemplate | null;
    open: boolean;
    onOpenChange: (open: boolean) => void;
}) {
    const queryClient = useQueryClient();
    const [name, setName] = useState(template?.name ?? "");
    const [description, setDescription] = useState(template?.description ?? "");
    const [isDefault, setIsDefault] = useState(template?.is_default ?? false);
    const headers = { "X-CSRFToken": getCookie("csrftoken") };
    const save = useMutation({
        mutationFn: () => {
            const data = { name: name.trim(), description, is_default: isDefault };
            return template
                ? api.api_MilestoneTemplates_partial_update(data, { params: { id: template.id }, headers })
                : api.api_MilestoneTemplates_create(data, { headers });
        },
        onSuccess: () => {
            queryClient.invalidateQueries(matchKey(["milestoneTemplates"]));
            toast.success(template ? "Template saved" : "Template created");
            onOpenChange(false);
        },
        onError: () => toast.error(template ? "Failed to save template" : "Failed to create template"),
    });
    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>{template ? "Edit template" : "New milestone template"}</DialogTitle>
                    <DialogDescription>
                        A set of stages an order moves through, shown to the customer as a progress bar.
                    </DialogDescription>
                </DialogHeader>
                <div className="space-y-4">
                    <div className="space-y-1.5">
                        <Label htmlFor="mt-name">Name</Label>
                        <Input id="mt-name" value={name} onChange={(e) => setName(e.target.value)} />
                    </div>
                    <div className="space-y-1.5">
                        <Label htmlFor="mt-desc">Description</Label>
                        <Textarea id="mt-desc" value={description} onChange={(e) => setDescription(e.target.value)} />
                    </div>
                    <div className="flex items-center justify-between rounded-md border p-3">
                        <div>
                            <Label htmlFor="mt-default">Default for new orders</Label>
                            <p className="text-xs text-muted-foreground">Orders created without a template get this one.</p>
                        </div>
                        <Switch id="mt-default" checked={isDefault} onCheckedChange={setIsDefault} />
                    </div>
                </div>
                <DialogFooter>
                    <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
                    <Button onClick={() => save.mutate()} disabled={!name.trim() || save.isPending}>
                        {save.isPending ? "Saving…" : template ? "Save" : "Create template"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

function MilestoneRow({
    milestone,
    isFirst,
    isLast,
    onMove,
    onUpdate,
    onDelete,
}: {
    milestone: Milestone;
    isFirst: boolean;
    isLast: boolean;
    onMove: (direction: "up" | "down") => void;
    onUpdate: (field: string, value: any) => void;
    onDelete: () => void;
}) {
    return (
        <div className="flex items-center gap-2 py-2 border-b last:border-0">
            {/* Order controls */}
            <div className="flex flex-col">
                <Button
                    variant="ghost" size="icon" className="h-5 w-5"
                    onClick={() => onMove("up")} disabled={isFirst}
                >
                    <ChevronUp className="h-3 w-3" />
                </Button>
                <Button
                    variant="ghost" size="icon" className="h-5 w-5"
                    onClick={() => onMove("down")} disabled={isLast}
                >
                    <ChevronDown className="h-3 w-3" />
                </Button>
            </div>

            {/* Order number */}
            <span className="text-xs text-muted-foreground w-6 text-center">
                {milestone.display_order + 1}
            </span>

            {/* Name */}
            <Input
                value={milestone.name}
                onChange={(e) => onUpdate("name", e.target.value)}
                className="flex-1 h-8 text-sm"
                placeholder="Internal name"
            />

            {/* Display name */}
            <Input
                value={milestone.customer_display_name}
                onChange={(e) => onUpdate("customer_display_name", e.target.value)}
                className="flex-1 h-8 text-sm"
                placeholder="Customer display name (optional)"
            />

            {/* Active toggle */}
            <div className="flex items-center gap-1">
                <Switch
                    checked={milestone.is_active}
                    onCheckedChange={(checked) => onUpdate("is_active", checked)}
                    className="scale-75"
                />
                <span className="text-xs text-muted-foreground w-12">
                    {milestone.is_active ? "Active" : "Inactive"}
                </span>
            </div>

            {/* Delete */}
            <Button
                variant="ghost" size="icon" className="h-7 w-7 text-muted-foreground hover:text-destructive"
                onClick={onDelete}
            >
                <Trash2 className="h-3.5 w-3.5" />
            </Button>
        </div>
    );
}

export function MilestonesEditorPage() {
    const [editing, setEditing] = useState<MilestoneTemplate | null | undefined>(undefined);
    const queryClient = useQueryClient();
    const [showArchived, setShowArchived] = useState(false);
    const [historyFor, setHistoryFor] = useState<MilestoneTemplate | null>(null);
    // `include_archived` isn't in the endpoint's declared queries; the API reads it.
    const { data: templates, isLoading } = useListMilestoneTemplates(
        (showArchived ? { include_archived: "true" } : undefined) as never);
    const setArchived = useMutation({
        mutationFn: ({ id, archived }: { id: string; archived: boolean }) =>
            (endpointFn("MilestoneTemplates", "partial_update") as (d: unknown, c: unknown) => Promise<unknown>)(
                { archived },
                { params: { id }, queries: { include_archived: "true" }, headers: { "X-CSRFToken": getCookie("csrftoken") } },
            ),
        onSuccess: (_d, v) => {
            queryClient.invalidateQueries(matchKey(["milestoneTemplates"]));
            toast.success(v.archived ? "Template archived" : "Template restored");
        },
        onError: () => toast.error("Couldn't change that template."),
    });
    const [, setSaving] = useState(false);

    // The action sets pagination_class=None, so the response is a bare array and
    // `milestones` is a required list on every template -- no shape probing needed.
    const safeTemplates = (templates ?? []) as MilestoneTemplate[];

    const updateMilestone = useMutation({
        mutationFn: ({ id, data }: { id: string; data: any }) =>
            api.api_Milestones_partial_update(data, {
                params: { id },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => queryClient.invalidateQueries(matchKey(["milestoneTemplates"])),
    });

    const createMilestone = useMutation({
        mutationFn: (data: Parameters<typeof api.api_Milestones_create>[0]) =>
            api.api_Milestones_create(data, {
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            queryClient.invalidateQueries(matchKey(["milestoneTemplates"]));
            toast.success("Milestone added");
        },
    });

    const deleteMilestone = useMutation({
        mutationFn: (id: string) =>
            api.api_Milestones_destroy(undefined, {
                params: { id },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            queryClient.invalidateQueries(matchKey(["milestoneTemplates"]));
            toast.success("Milestone removed");
        },
    });

    const handleUpdate = async (milestone: Milestone, field: string, value: any) => {
        try {
            await updateMilestone.mutateAsync({ id: milestone.id, data: { [field]: value } });
        } catch {
            toast.error("Failed to update milestone");
        }
    };

    const handleMove = async (template: MilestoneTemplate, milestone: Milestone, direction: "up" | "down") => {
        const sorted = [...template.milestones].sort((a, b) => a.display_order - b.display_order);
        const idx = sorted.findIndex(m => m.id === milestone.id);
        const swapIdx = direction === "up" ? idx - 1 : idx + 1;
        if (swapIdx < 0 || swapIdx >= sorted.length) return;

        const other = sorted[swapIdx];
        try {
            setSaving(true);
            await updateMilestone.mutateAsync({ id: milestone.id, data: { display_order: other.display_order } });
            await updateMilestone.mutateAsync({ id: other.id, data: { display_order: milestone.display_order } });
        } catch {
            toast.error("Failed to reorder");
        } finally {
            setSaving(false);
        }
    };

    const handleAdd = async (template: MilestoneTemplate) => {
        const maxOrder = template.milestones.reduce((max, m) => Math.max(max, m.display_order), -1);
        try {
            await createMilestone.mutateAsync({
                template: template.id,
                name: "New Milestone",
                customer_display_name: "",
                display_order: maxOrder + 1,
                description: "",
                is_active: true,
            });
        } catch {
            toast.error("Failed to add milestone");
        }
    };

    const handleDelete = async (id: string) => {
        try {
            await deleteMilestone.mutateAsync(id);
        } catch {
            toast.error("Failed to delete milestone");
        }
    };

    if (isLoading) {
        return (
            <div className="container mx-auto p-6 max-w-3xl">
                <Skeleton className="h-8 w-48 mb-6" />
                <Skeleton className="h-64 w-full" />
            </div>
        );
    }

    return (
        <div className="container mx-auto p-6 max-w-3xl">
            {/* Header */}
            <div className="mb-6">
                <Link to="/admin/data-management"className="inline-flex items-center text-sm text-muted-foreground hover:text-foreground mb-4">
                    <ArrowLeft className="h-4 w-4 mr-1" />
                    Back to Data management
                </Link>
                <div className="flex items-start justify-between gap-4">
                    <div>
                        <h1 className="text-2xl font-bold">Order Milestones</h1>
                        <p className="text-sm text-muted-foreground">
                            Define the business stages orders pass through. Shown as a progress bar on the customer portal.
                        </p>
                    </div>
                    <div className="flex items-center gap-3">
                        <div className="flex items-center gap-2">
                            <Switch id="mt-show-archived" checked={showArchived} onCheckedChange={setShowArchived} />
                            <Label htmlFor="mt-show-archived" className="text-sm font-normal">Show archived</Label>
                        </div>
                        <Button size="sm" onClick={() => setEditing(null)}>
                            <Plus className="h-4 w-4 mr-1" /> New template
                        </Button>
                    </div>
                </div>
            </div>
            <Dialog open={!!historyFor} onOpenChange={(v) => !v && setHistoryFor(null)}>
                <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-2xl">
                    <DialogHeader>
                        <DialogTitle>{historyFor?.name}</DialogTitle>
                        <DialogDescription>Every revision of this template.</DialogDescription>
                    </DialogHeader>
                    {historyFor && <RecordHistoryCard endpoint="MilestoneTemplates" id={historyFor.id} model="milestonetemplate" />}
                </DialogContent>
            </Dialog>
            {editing !== undefined && (
                <TemplateDialog
                    key={editing?.id ?? "new"}
                    template={editing}
                    open
                    onOpenChange={(o) => { if (!o) setEditing(undefined); }}
                />
            )}

            {safeTemplates.length === 0 ? (
                /* Empty state */
                <Card>
                    <CardContent className="py-12 text-center">
                        <p className="text-muted-foreground mb-4">No milestone templates yet</p>
                        <p className="text-sm text-muted-foreground mb-4">
                            Milestones are created automatically when you connect a CRM integration,
                            or you can start a template here.
                        </p>
                        <Button size="sm" onClick={() => setEditing(null)}>
                            <Plus className="h-4 w-4 mr-1" /> New template
                        </Button>
                    </CardContent>
                </Card>
            ) : (
                safeTemplates.map((template) => {
                    const sorted = [...template.milestones].sort((a, b) => a.display_order - b.display_order);
                    return (
                        <Card key={template.id} className="mb-6">
                            <CardHeader className="pb-2">
                                <div className="flex items-center justify-between">
                                    <div>
                                        <CardTitle className="text-lg">{template.name}</CardTitle>
                                        {template.description && (
                                            <CardDescription>{template.description}</CardDescription>
                                        )}
                                    </div>
                                    <div className="flex items-center gap-2">
                                        {template.archived && <Badge variant="outline">Archived</Badge>}
                                        {template.is_default && (
                                            <Badge variant="secondary">Default</Badge>
                                        )}
                                        <Button variant="ghost" size="icon" className="h-8 w-8"
                                            aria-label={`History of ${template.name}`} onClick={() => setHistoryFor(template)}>
                                            <History className="h-4 w-4" />
                                        </Button>
                                        {!template.archived && (
                                            <Button variant="ghost" size="icon" className="h-8 w-8"
                                                aria-label={`Edit ${template.name}`} onClick={() => setEditing(template)}>
                                                <Pencil className="h-4 w-4" />
                                            </Button>
                                        )}
                                        <Button variant="ghost" size="icon" className="h-8 w-8"
                                            aria-label={template.archived ? `Restore ${template.name}` : `Archive ${template.name}`}
                                            disabled={setArchived.isPending}
                                            onClick={async () => {
                                                if (template.archived || await confirmAction({
                                                    title: `Archive ${template.name}?`,
                                                    description: `Archive ${template.name}? Orders using it keep it; new orders can't pick it.`,
                                                    confirmLabel: "Archive",
                                                    destructive: true,
                                                })) {
                                                    setArchived.mutate({ id: template.id, archived: !template.archived });
                                                }
                                            }}>
                                            {template.archived ? <ArchiveRestore className="h-4 w-4" /> : <Archive className="h-4 w-4" />}
                                        </Button>
                                    </div>
                                </div>
                                {/* Column headers */}
                                <div className="flex items-center gap-2 pt-3 text-xs text-muted-foreground border-b pb-2">
                                    <div className="w-[52px]" /> {/* Order controls + number */}
                                    <span className="flex-1">Internal Name</span>
                                    <span className="flex-1">Display Name</span>
                                    <span className="w-[76px]">Active</span>
                                    <span className="w-7" /> {/* Delete */}
                                </div>
                            </CardHeader>
                            <CardContent className="pt-0">
                                {sorted.map((milestone, idx) => (
                                    <MilestoneRow
                                        key={milestone.id}
                                        milestone={milestone}
                                        isFirst={idx === 0}
                                        isLast={idx === sorted.length - 1}
                                        onMove={(dir) => handleMove(template, milestone, dir)}
                                        onUpdate={(field, value) => handleUpdate(milestone, field, value)}
                                        onDelete={() => handleDelete(milestone.id)}
                                    />
                                ))}
                                <Button
                                    variant="outline" size="sm" className="mt-3 w-full"
                                    onClick={() => handleAdd(template)}
                                    disabled={createMilestone.isPending}
                                >
                                    {createMilestone.isPending
                                        ? <Loader2 className="h-4 w-4 mr-1 animate-spin" />
                                        : <Plus className="h-4 w-4 mr-1" />
                                    }
                                    Add Milestone
                                </Button>
                            </CardContent>
                        </Card>
                    );
                })
            )}
        </div>
    );
}
