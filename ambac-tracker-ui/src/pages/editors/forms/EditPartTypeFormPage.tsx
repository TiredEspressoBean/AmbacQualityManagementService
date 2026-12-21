"use client"
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { RecordArchiveCard } from "@/components/data-management/RecordArchiveCard";
import {useEffect, useState} from "react";
import {toast} from "sonner";
import {ArrowLeft, Plus, Pencil, Trash2} from "lucide-react";
import {useForm} from "react-hook-form";
import {zodResolver} from "@hookform/resolvers/zod";
import {z} from "zod";
import { queryOptions,useQuery} from "@tanstack/react-query";
import {Button} from "@/components/ui/button";
import {Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage} from "@/components/ui/form";
import {Input} from "@/components/ui/input";
import {Combobox} from "@/components/ui/combobox";
import {Checkbox} from "@/components/ui/checkbox";
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from "@/components/ui/select";
import {Card, CardContent, CardHeader, CardTitle} from "@/components/ui/card";
import {Badge} from "@/components/ui/badge";
import {
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
} from "@/components/ui/table";
import {Link, useNavigate, useParams} from "@tanstack/react-router";

import {useRetrievePartType} from "@/hooks/useRetrievePartType";
import {useCreatePartType} from "@/hooks/useCreatePartType";
import {useUpdatePartType} from "@/hooks/useUpdatePartType";
import {DocumentUploader} from "@/pages/editors/forms/DocumentUploader.tsx";
import {api, schemas} from "@/lib/api/generated";
import {ReportButton} from "@/components/reports/ReportButton";
import {isFieldRequired} from "@/lib/zod-config";
import {usePermissionSet} from "@/hooks/useMyPermissions";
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
import {BomLineDialog, type BomLine} from "@/components/bom/BomLineDialog";
import {useCreateBom, useReleaseBom, useCreateBomRevision, useDeleteBomLine} from "@/hooks/useBom";
import {useRetrieveSteps} from "@/hooks/useRetrieveSteps";
import {DataIOButtons} from "@/components/data-io-buttons";
import {hasEndpoint} from "@/lib/api/endpoint-fn";
import {PartTypeLifeLimitsPanel} from "@/components/life-limits/PartTypeLifeLimitsPanel";
import { DisassemblyBomPanel } from "@/components/reman/DisassemblyBomPanel";
import { RebuildLevelsPanel } from "@/components/reman/RebuildLevelsPanel";
import {
    DEFAULT_RECEIVING_CONTROLS, ReceivingControlsFields, receivingControlsOf, type ReceivingControls,
} from "@/components/receiving/ReceivingControlsFields";
import { ABC_HINT, AbcClassSelect, CountStatusLine, type AbcClass } from "@/components/inventory/AbcClassSelect";

const supplierPickerOptions = () =>
    queryOptions({
        queryKey: ["companies", "part-type-supplier-picker"] as const,
        queryFn: () => api.api_Companies_list({queries: {limit: 500, ordering: "name", is_supplier: true}}) as Promise<{
            results?: Array<{ id: string | number; name: string }>
        }>,
    });

const bomListOptions = (partTypeId: string) =>
    queryOptions({
        // The assembly BOM only: a core's DISASSEMBLY BOM isn't what it's built to.
        queryKey: ["BOMs", "list", {part_type: partTypeId, bom_type: "ASSEMBLY"}] as const,
        queryFn: () =>
            api.api_BOMs_list({queries: {part_type: partTypeId, bom_type: "ASSEMBLY", limit: 100}}) as Promise<
                z.infer<typeof schemas.PaginatedBOMListList>
            >,
    });

const bomDetailOptions = (bomId: string | undefined) =>
    queryOptions({
        queryKey: ["BOMs", "detail", bomId] as const,
        queryFn: () =>
            api.api_BOMs_retrieve({params: {id: bomId!}}) as Promise<BomDetail>,
        enabled: !!bomId,
    });

// Use generated schema - error messages handled by global error map
const formSchema = schemas.PartTypesRequest.pick({
    name: true,
    ID_prefix: true,
    ERP_id: true,
    can_make: true,
    can_buy: true,
    can_recover: true,
    requires_supplier_qualification: true,
    requires_part_approval: true,
    default_disassembly_process: true,
    purchase_lead_time_days: true,
    safety_stock: true,
    abc_class: true,
    itar_controlled: true,
    eccn: true,
    usml_category: true,
});

type FormValues = z.infer<typeof formSchema>;

const NO_PROCESS = "__none__";

// Pre-compute required fields for labels
const required = {
    name: isFieldRequired(formSchema.shape.name),
    ID_prefix: isFieldRequired(formSchema.shape.ID_prefix),
    ERP_id: isFieldRequired(formSchema.shape.ERP_id),
    itar_controlled: isFieldRequired(formSchema.shape.itar_controlled),
    eccn: isFieldRequired(formSchema.shape.eccn),
    usml_category: isFieldRequired(formSchema.shape.usml_category),
};

export default function PartTypeFormPage() {
    const params = useParams({strict: false});
    const mode = params.id ? "edit" : "create";
    const partTypeId = params.id;

    const {data: partType} = useRetrievePartType({params: {id: partTypeId!}}, {enabled: mode === "edit" && !!partTypeId});

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema), defaultValues: {
            name: "",
            ID_prefix: "",
            ERP_id: "",
            can_make: true,
            can_buy: false,
            can_recover: false,
            requires_supplier_qualification: false,
            requires_part_approval: false,
            default_disassembly_process: null,
            purchase_lead_time_days: null,
            safety_stock: null,
            abc_class: "C",
            itar_controlled: false,
            eccn: "",
            usml_category: "",
        },
    });

    // Preferred-supplier combobox (nullable FK) — kept out of RHF like the
    // material/fixture forms.
    const [supplierId, setSupplierId] = useState<string | null>(null);
    // Receiving controls (buying unit, CoC / heat-number holds) — also kept out of RHF.
    const [receiving, setReceiving] = useState<ReceivingControls>(DEFAULT_RECEIVING_CONTROLS);
    const {data: companiesPage} = useQuery(supplierPickerOptions());
    const suppliers = (companiesPage?.results ?? []).map((c) => ({id: String(c.id), name: c.name}));

    useEffect(() => {
        if (mode === "edit" && partType) {
            form.reset({
                name: partType.name ?? "",
                ID_prefix: partType.ID_prefix ?? "",
                ERP_id: partType.ERP_id ?? "",
                can_make: (partType as { can_make?: boolean }).can_make ?? true,
                can_buy: (partType as { can_buy?: boolean }).can_buy ?? false,
                can_recover: partType.can_recover ?? false,
                requires_supplier_qualification: partType.requires_supplier_qualification ?? false,
                requires_part_approval: partType.requires_part_approval ?? false,
                default_disassembly_process: partType.default_disassembly_process ?? null,
                purchase_lead_time_days:
                    (partType as { purchase_lead_time_days?: number | null }).purchase_lead_time_days ?? null,
                safety_stock: partType.safety_stock ?? null,
                abc_class: (partType as { abc_class?: AbcClass }).abc_class ?? "C",
                itar_controlled: partType.itar_controlled ?? false,
                eccn: partType.eccn ?? "",
                usml_category: partType.usml_category ?? "",
            });
            const ps = (partType as { preferred_supplier?: string | null }).preferred_supplier;
            setSupplierId(ps != null ? String(ps) : null);
            setReceiving(receivingControlsOf(partType as Partial<ReceivingControls>));
        }
    }, [mode, partType, form]);

    // Teardown processes for this part type, for the default-disassembly picker.
    const {data: disassemblyPage} = useQuery({
        queryKey: ["Processes", "list", {part_type: partTypeId, is_disassembly: true}],
        queryFn: () => api.api_Processes_list({queries: {part_type: partTypeId!, is_disassembly: true, limit: 100}}),
        enabled: mode === "edit" && !!partTypeId,
    });
    const disassemblyProcesses = (disassemblyPage?.results ?? []) as Array<{ id: string; name: string; version?: number }>;

    const createPartType = useCreatePartType();
    const updatePartType = useUpdatePartType();

    const navigate = useNavigate();

    function onSubmit(raw: FormValues) {
        const values = {...raw, preferred_supplier: supplierId, ...receiving} as FormValues;
        if (mode === "edit" && partTypeId) {
            updatePartType.mutate({id: partTypeId, data: values}, {
                onSuccess: () => {
                    toast.success("Part Type updated successfully!");
                }, onError: (error) => {
                    console.error("Failed to update part type:", error);
                    toast.error("Failed to update the part type.");
                },
            });
        } else {
            createPartType.mutate(values, {
                onSuccess: (created) => {
                    toast.success("Part Type created successfully!");
                    // Go to the new record — staying on /new with a blank form read as
                    // if nothing had been saved (Engineering walk).
                    const id = (created as { id?: string | number } | undefined)?.id;
                    if (id != null) navigate({to: "/editor/part-types/$id/edit", params: {id: String(id)}});
                    else form.reset();
                }, onError: (error) => {
                    console.error("Failed to create part type:", error);
                    toast.error("Failed to create the part type.");
                },
            });
        }
    }

    return (<div className="px-6">
        {/* A back link and a title: the create page had neither (A4). */}
        <div className="mx-auto max-w-3xl pt-10">
            <Link to="/editor/part-types"
                className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                <ArrowLeft className="mr-1 h-4 w-4" /> Part types
            </Link>
            <h1 className="text-3xl font-bold">{mode === "edit" ? "Edit part type" : "New part type"}</h1>
        </div>
        <Form {...form}>
            <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-8 max-w-3xl mx-auto py-8">
                <FormField
                    control={form.control}
                    name="name"
                    render={({field}) => (<FormItem>
                        <FormLabel required={required.name}>Name</FormLabel>
                        <FormControl>
                            <Input placeholder="e.g. Fuel Rail" {...field} />
                        </FormControl>
                        <FormDescription>The name of this type of part</FormDescription>
                        <FormMessage/>
                    </FormItem>)}
                />

                <div className="grid grid-cols-2 gap-4">
                    <FormField
                        control={form.control}
                        name="ID_prefix"
                        render={({field}) => (<FormItem>
                            <FormLabel required={required.ID_prefix}>ERP ID Prefix</FormLabel>
                            <FormControl>
                                <Input placeholder="e.g. FR" {...field} value={field.value ?? ""} />
                            </FormControl>
                            <FormDescription>Prefix for ERP-generated part numbers</FormDescription>
                            <FormMessage/>
                        </FormItem>)}
                    />

                    <FormField
                        control={form.control}
                        name="ERP_id"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel required={required.ERP_id}>ERP ID</FormLabel>
                                <FormControl>
                                    <Input placeholder="e.g. SV852-8R" {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormDescription>Unique ERP identifier</FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />
                </div>

                {/* Sourcing — make/buy is an attribute of the part, not an identity:
                    a dual-sourced part (made normally, bought when slammed) sets both. */}
                <div className="space-y-3 rounded-md border p-4">
                    <div>
                        <h3 className="text-sm font-medium">Sourcing</h3>
                        <p className="text-sm text-muted-foreground">
                            How this part is obtained. Both may be checked for a dual-sourced part.
                        </p>
                    </div>
                    <div className="grid grid-cols-2 gap-4">
                        <FormField
                            control={form.control}
                            name="can_make"
                            render={({field}) => (
                                <FormItem className="flex flex-row items-start space-x-3 space-y-0">
                                    <FormControl>
                                        <Checkbox checked={field.value ?? true} onCheckedChange={field.onChange}/>
                                    </FormControl>
                                    <div className="space-y-1 leading-none">
                                        <FormLabel>Made in-house</FormLabel>
                                        <FormDescription>Produced via a process; shortages spawn child work orders</FormDescription>
                                    </div>
                                </FormItem>
                            )}
                        />
                        <FormField
                            control={form.control}
                            name="can_buy"
                            render={({field}) => (
                                <FormItem className="flex flex-row items-start space-x-3 space-y-0">
                                    <FormControl>
                                        <Checkbox checked={field.value ?? false} onCheckedChange={field.onChange}/>
                                    </FormControl>
                                    <div className="space-y-1 leading-none">
                                        <FormLabel>Purchased</FormLabel>
                                        <FormDescription>Bought from a supplier; received lots run the incoming-quality gates</FormDescription>
                                    </div>
                                </FormItem>
                            )}
                        />
                        <FormField
                            control={form.control}
                            name="can_recover"
                            render={({field}) => (
                                <FormItem className="flex flex-row items-start space-x-3 space-y-0">
                                    <FormControl>
                                        <Checkbox checked={field.value ?? false} onCheckedChange={field.onChange}/>
                                    </FormControl>
                                    <div className="space-y-1 leading-none">
                                        <FormLabel>Can be recovered</FormLabel>
                                        <FormDescription>A used one can be recovered from a torn-down core and put back into service (rotable / repairable). Leave off for expendables — seals, gaskets, lockwire</FormDescription>
                                    </div>
                                </FormItem>
                            )}
                        />
                    </div>
                    {form.watch("can_buy") && (
                        <div className="grid grid-cols-2 gap-4">
                            <FormField
                                control={form.control}
                                name="purchase_lead_time_days"
                                render={({field}) => (
                                    <FormItem>
                                        <FormLabel>Preferred supplier&rsquo;s lead time (days)</FormLabel>
                                        <FormControl>
                                            <Input
                                                type="number" min={0} placeholder="e.g. 14"
                                                value={field.value ?? ""}
                                                onChange={(e) => field.onChange(
                                                    e.target.value === "" ? null : Number(e.target.value))}
                                            />
                                        </FormControl>
                                        <FormDescription>Drives the order-by date on the sourcing report</FormDescription>
                                        <FormMessage/>
                                    </FormItem>
                                )}
                            />
                            <FormItem>
                                <FormLabel>Preferred supplier</FormLabel>
                                <FormControl>
                                    <Combobox
                                        value={supplierId ?? null}
                                        onChange={(v) => setSupplierId(v)}
                                        options={suppliers.map((s) => ({ value: String(s.id), label: s.name }))}
                                        clearLabel="None"
                                        placeholder="None"
                                        searchPlaceholder="Search suppliers..."
                                        emptyText="No suppliers found."
                                    />
                                </FormControl>
                                <FormDescription>Default supplier when this part is bought</FormDescription>
                            </FormItem>
                            <FormField
                                control={form.control}
                                name="safety_stock"
                                render={({field}) => (
                                    <FormItem>
                                        <FormLabel>Safety stock</FormLabel>
                                        <FormControl>
                                            <Input
                                                type="number" min={0} step="any" placeholder="None"
                                                value={field.value ?? ""}
                                                onChange={(e) => field.onChange(e.target.value === "" ? null : e.target.value)}
                                            />
                                        </FormControl>
                                        <FormDescription>
                                            Held back from planning, so the sourcing report warns while there&rsquo;s still stock to react with
                                        </FormDescription>
                                        <FormMessage/>
                                    </FormItem>
                                )}
                            />
                            <FormField
                                control={form.control}
                                name="abc_class"
                                render={({ field }) => (
                                    <FormItem>
                                        <FormLabel>Cycle-count class</FormLabel>
                                        <FormControl>
                                            <AbcClassSelect value={field.value as AbcClass | undefined} onChange={field.onChange} />
                                        </FormControl>
                                        <FormDescription>{ABC_HINT}</FormDescription>
                                        {mode === "edit" && partTypeId && <CountStatusLine item={{ part_type: partTypeId }} />}
                                        <FormMessage />
                                    </FormItem>
                                )}
                            />
                            <div className="col-span-2">
                                <ReceivingControlsFields value={receiving} onChange={setReceiving} />
                            </div>
                            <FormField
                                control={form.control}
                                name="requires_supplier_qualification"
                                render={({field}) => (
                                    <FormItem className="flex flex-row items-start space-x-3 space-y-0">
                                        <FormControl>
                                            <Checkbox checked={field.value ?? false} onCheckedChange={field.onChange}/>
                                        </FormControl>
                                        <div className="space-y-1 leading-none">
                                            <FormLabel>Requires supplier qualification</FormLabel>
                                            <FormDescription>A received lot is held unless its supplier has an approved qualification</FormDescription>
                                        </div>
                                    </FormItem>
                                )}
                            />
                            <FormField
                                control={form.control}
                                name="requires_part_approval"
                                render={({field}) => (
                                    <FormItem className="flex flex-row items-start space-x-3 space-y-0">
                                        <FormControl>
                                            <Checkbox checked={field.value ?? false} onCheckedChange={field.onChange}/>
                                        </FormControl>
                                        <div className="space-y-1 leading-none">
                                            <FormLabel>Requires part approval</FormLabel>
                                            <FormDescription>A received lot is held unless this part from that supplier has an active part approval (PPAP / FAI)</FormDescription>
                                        </div>
                                    </FormItem>
                                )}
                            />
                        </div>
                    )}
                </div>

                {mode === "edit" && disassemblyProcesses.length > 0 && (
                    <FormField
                        control={form.control}
                        name="default_disassembly_process"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel>Default disassembly process</FormLabel>
                                <Select value={field.value ? String(field.value) : NO_PROCESS}
                                        onValueChange={(v) => field.onChange(v === NO_PROCESS ? null : v)}>
                                    <FormControl>
                                        <SelectTrigger className="w-[320px]"><SelectValue/></SelectTrigger>
                                    </FormControl>
                                    <SelectContent>
                                        <SelectItem value={NO_PROCESS}>None — the operator picks</SelectItem>
                                        {disassemblyProcesses.map((p) => (
                                            <SelectItem key={p.id} value={String(p.id)}>{p.name} · v{p.version}</SelectItem>
                                        ))}
                                    </SelectContent>
                                </Select>
                                <FormDescription>Preselected in the teardown dialog for this part type</FormDescription>
                                <FormMessage/>
                            </FormItem>
                        )}
                    />
                )}

                <FormField
                    control={form.control}
                    name="itar_controlled"
                    render={({field}) => (
                        <FormItem className="flex flex-row items-start space-x-3 space-y-0 rounded-md border p-4">
                            <FormControl>
                                <Checkbox
                                    checked={field.value ?? false}
                                    onCheckedChange={field.onChange}
                                />
                            </FormControl>
                            <div className="space-y-1 leading-none">
                                <FormLabel>ITAR Controlled</FormLabel>
                                <FormDescription>
                                    This part type is subject to ITAR export controls
                                </FormDescription>
                            </div>
                        </FormItem>
                    )}
                />

                <div className="grid grid-cols-2 gap-4">
                    <FormField
                        control={form.control}
                        name="eccn"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel required={required.eccn}>ECCN</FormLabel>
                                <FormControl>
                                    <Input placeholder="e.g. 9A003.a" {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormDescription>Export Control Classification Number</FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="usml_category"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel required={required.usml_category}>USML Category</FormLabel>
                                <FormControl>
                                    <Input placeholder="e.g. IV(h)" {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormDescription>US Munitions List category</FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />
                </div>

                <div className="flex justify-end gap-2">
                    <Button type="button" variant="outline" asChild>
                        <Link to="/editor/part-types">Cancel</Link>
                    </Button>
                    <Button type="submit" disabled={createPartType.isPending || updatePartType.isPending}>
                        {mode === "edit" ? updatePartType.isPending ? "Saving…" : "Save changes" : createPartType.isPending ? "Creating…" : "Create part type"}
                    </Button>
                </div>
            </form>
        </Form>
        {mode === "edit" && partTypeId && (
            <div className="max-w-3xl mx-auto py-6">
                <BomPanel partTypeId={partTypeId} />
            </div>)}
        {mode === "edit" && partTypeId && (
            <div className="max-w-3xl mx-auto py-6">
                <PartTypeLifeLimitsPanel partTypeId={partTypeId} />
            </div>)}
        {mode === "edit" && partTypeId && (
            <div className="max-w-3xl mx-auto py-6">
                <DisassemblyBomPanel partTypeId={partTypeId} />
            </div>)}
        {mode === "edit" && partTypeId && (
            <div className="max-w-3xl mx-auto py-6">
                <RebuildLevelsPanel partTypeId={partTypeId} />
            </div>)}
        {mode === "edit" && partTypeId && (
            <div className="max-w-3xl mx-auto py-6">
                <div className="space-y-6"><RecordHistoryCard endpoint="PartTypes" id={partTypeId} model="parttypes" /><RecordArchiveCard endpoint="PartTypes" id={partTypeId} model="parttypes" /></div>
            </div>)}
        {mode === "edit" && partTypeId && (

            <div className="max-w-3xl mx-auto py-6">
                <h3 className="text-lg font-semibold">Attach Documents</h3>
                <DocumentUploader objectId={partTypeId} contentType="parttypes" title=""/>
            </div>)}
    </div>);
}

// ---------------------------------------------------------------------------
// Bill of Materials panel — read-only view of the part type's BOM.
//   * lists the part type's ASSEMBLY BOMs, picks an open DRAFT, else the one in force
//     (RELEASED, newest version — the server's BOM.in_force), else the newest;
//   * fetches the chosen BOM's detail (with nested lines) to render the table.
// ---------------------------------------------------------------------------

type BomListItem = z.infer<typeof schemas.BOMList>;
type BomDetail = z.infer<typeof schemas.BOM>;

function pickBom(boms: BomListItem[]): BomListItem | undefined {
    if (boms.length === 0) return undefined;
    // Newest version first. Not by revision: a new version copies the revision text, so
    // "highest revision" picked the superseded BOM (batch 61).
    const byVersionDesc = (a: BomListItem, b: BomListItem) => (b.version ?? 0) - (a.version ?? 0);
    // Prefer an editable DRAFT (that's what you'd be working on), then the
    // one in force (RELEASED), then whatever's newest.
    const draft = boms.filter((b) => b.status === "DRAFT").sort(byVersionDesc);
    if (draft.length > 0) return draft[0];
    const released = boms.filter((b) => b.status === "RELEASED").sort(byVersionDesc);
    if (released.length > 0) return released[0];
    return [...boms].sort(byVersionDesc)[0];
}

function BomPanel({partTypeId}: {partTypeId: string}) {
    const {data: bomList, isLoading: listLoading} = useQuery(bomListOptions(partTypeId));

    const chosen = pickBom(bomList?.results ?? []);

    const {data: bom, isLoading: detailLoading} = useQuery(bomDetailOptions(chosen?.id));

    const lines = bom?.lines ?? [];
    // BOM authoring is change-control tier: status gates *which* BOM is
    // editable (DRAFT only); the perm gates *who* sees authoring controls.
    const canAuthor = usePermissionSet().hasAny("add_bom", "change_bom", "change_bomline");
    const isDraft = chosen?.status === "DRAFT" && canAuthor;

    // The assembly's own process steps — the ops a line can be "consumed at".
    const {data: stepsData} = useRetrieveSteps({ part_type: partTypeId, limit: 500 });
    const steps = (stepsData?.results ?? [])
        .filter((s) => s?.id)
        .map((s) => ({ id: String(s.id), name: s.name as string }));

    // Mutations + dialog state for inline authoring.
    const createBom = useCreateBom();
    const releaseBom = useReleaseBom();
    const createRevision = useCreateBomRevision();
    const deleteLine = useDeleteBomLine();

    const [lineDialogOpen, setLineDialogOpen] = useState(false);
    const [editingLine, setEditingLine] = useState<BomLine | null>(null);
    const [deletingLineId, setDeletingLineId] = useState<string | null>(null);

    const openAddLine = () => { setEditingLine(null); setLineDialogOpen(true); };
    const openEditLine = (line: BomLine) => { setEditingLine(line); setLineDialogOpen(true); };

    return (
        <Card>
            <CardHeader>
                <div className="flex items-center justify-between">
                    <CardTitle className="text-lg">Bill of Materials</CardTitle>
                    <div className="flex items-center gap-2">
                        {/* Lifecycle action depends on the chosen BOM's status. */}
                        {!chosen && !listLoading && canAuthor && (
                            <Button size="sm" onClick={() => createBom.mutate(partTypeId)} disabled={createBom.isPending}>
                                <Plus className="mr-1 h-4 w-4" /> Create BOM
                            </Button>
                        )}
                        {isDraft && (
                            <Button
                                size="sm"
                                variant="outline"
                                onClick={() => chosen && releaseBom.mutate(String(chosen.id))}
                                disabled={releaseBom.isPending || lines.length === 0}
                                title={lines.length === 0 ? "Add at least one line first" : "Release for production"}
                            >
                                Release
                            </Button>
                        )}
                        {chosen && chosen.status !== "DRAFT" && canAuthor && (
                            <Button
                                size="sm"
                                variant="outline"
                                onClick={() => createRevision.mutate(String(chosen.id))}
                                disabled={createRevision.isPending}
                                title="Start an editable draft copy"
                            >
                                New revision
                            </Button>
                        )}
                        {/* One sheet of lines, the BOM named on every row. The export is
                            this part type's current BOMs (the BOMLines `bom__part_type`
                            filter) — empty, not the whole tenant, when it has none yet. */}
                        <DataIOButtons
                            endpoint="BOMLines"
                            displayName="BOM Lines"
                            invalidateKeys={[["BOMs"]]}
                            allowImport={canAuthor}
                            queryParams={{bom__part_type: partTypeId}}
                        />
                        <ReportButton
                            reportType="bom_report"
                            label="BOM Report"
                            params={chosen ? {id: chosen.id} : null}
                        />
                    </div>
                </div>
                {canAuthor && hasEndpoint("BOMLines", "import_create") && (
                    <p className="text-xs text-muted-foreground text-right">
                        Import: replaces this BOM's lines; creates a draft to release.
                    </p>
                )}
                {chosen && (
                    <div className="flex items-center gap-2 text-sm text-muted-foreground pt-1">
                        <span>Rev {chosen.revision}</span>
                        <span>·</span>
                        <Badge variant={chosen.status === "RELEASED" ? "default" : "secondary"}>
                            {chosen.status ?? "—"}
                        </Badge>
                        <span>·</span>
                        <span>{chosen.line_count} line{chosen.line_count === 1 ? "" : "s"}</span>
                        {canAuthor && !isDraft && chosen.status === "RELEASED" && (
                            <span className="italic">· released BOMs are read-only — use “New revision” to edit</span>
                        )}
                    </div>
                )}
            </CardHeader>
            <CardContent>
                {listLoading ? (
                    <p className="text-sm text-muted-foreground">Loading BOMs…</p>
                ) : !chosen ? (
                    <p className="text-sm text-muted-foreground">
                        No BOM yet for this part type. Create one to list the components it's built from.
                    </p>
                ) : detailLoading ? (
                    <p className="text-sm text-muted-foreground">Loading lines…</p>
                ) : (
                    <>
                        {lines.length === 0 ? (
                            <p className="text-sm text-muted-foreground">
                                {isDraft ? "This draft has no lines yet — add the first component." : "This BOM has no lines."}
                            </p>
                        ) : (
                            <Table>
                                <TableHeader>
                                    <TableRow>
                                        <TableHead>Find #</TableHead>
                                        <TableHead>Component</TableHead>
                                        <TableHead>Source</TableHead>
                                        <TableHead>Qty</TableHead>
                                        <TableHead>UoM</TableHead>
                                        <TableHead>Consumed at</TableHead>
                                        <TableHead>Optional</TableHead>
                                        <TableHead className="text-right">Usage %</TableHead>
                                        {isDraft && <TableHead className="w-20 text-right">Edit</TableHead>}
                                    </TableRow>
                                </TableHeader>
                                <TableBody>
                                    {lines.map((line) => {
                                        // Which column a line carries is independent of MAKE/BUY:
                                        // a BUY line can point at a raw material OR at a part
                                        // we're sourcing outside. Read the name off whichever
                                        // is set, not off the source, or bought parts show blank.
                                        const isBuy = line.source === "BUY";
                                        const label = line.material_name || line.component_type_name;
                                        return (
                                            <TableRow key={line.id}>
                                                <TableCell>{line.find_number || "—"}</TableCell>
                                                <TableCell className="font-medium">{label || "—"}</TableCell>
                                                <TableCell>
                                                    <Badge variant={isBuy ? "outline" : "secondary"}>
                                                        {isBuy ? "Buy" : "Make"}
                                                    </Badge>
                                                </TableCell>
                                                <TableCell>{line.quantity}</TableCell>
                                                <TableCell>{line.unit_of_measure || "—"}</TableCell>
                                                <TableCell className="text-muted-foreground">
                                                    {line.consumed_at_step_name || "Whole assembly"}
                                                </TableCell>
                                                <TableCell>{line.is_optional ? "Yes" : "No"}</TableCell>
                                                {/* Optional lines only: the share of units expected to use the part. */}
                                                <TableCell className="text-right tabular-nums">
                                                    {line.is_optional && line.usage_percent != null ? `${Number(line.usage_percent)}%` : ""}
                                                </TableCell>
                                                {isDraft && (
                                                    <TableCell className="text-right">
                                                        <Button variant="ghost" size="icon" title="Edit line"
                                                            onClick={() => openEditLine(line as BomLine)}>
                                                            <Pencil className="h-4 w-4" />
                                                        </Button>
                                                        <Button variant="ghost" size="icon" className="text-destructive"
                                                            title="Remove line" onClick={() => setDeletingLineId(String(line.id))}>
                                                            <Trash2 className="h-4 w-4" />
                                                        </Button>
                                                    </TableCell>
                                                )}
                                            </TableRow>
                                        );
                                    })}
                                </TableBody>
                            </Table>
                        )}

                        {isDraft && (
                            <Button variant="outline" size="sm" className="mt-3" onClick={openAddLine}>
                                <Plus className="mr-1 h-4 w-4" /> Add line
                            </Button>
                        )}
                    </>
                )}
            </CardContent>

            {/* Line create/edit dialog (DRAFT only) */}
            {chosen && (
                <BomLineDialog
                    open={lineDialogOpen}
                    onOpenChange={setLineDialogOpen}
                    bomId={String(chosen.id)}
                    line={editingLine}
                    steps={steps}
                />
            )}

            {/* Delete-line confirm */}
            <AlertDialog open={!!deletingLineId} onOpenChange={(o) => !o && setDeletingLineId(null)}>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>Remove this line?</AlertDialogTitle>
                        <AlertDialogDescription>
                            It will be removed from this draft BOM. This can't be undone.
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogCancel>Cancel</AlertDialogCancel>
                        <AlertDialogAction
                            className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                            onClick={() => {
                                if (deletingLineId) deleteLine.mutate(deletingLineId, {onSettled: () => setDeletingLineId(null)});
                            }}
                        >
                            Remove
                        </AlertDialogAction>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </Card>
    );
}
