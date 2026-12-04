"use client"
import { apiErrorBody, apiErrorField, apiErrorMessage } from "@/lib/api/describeApiError"
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { Combobox } from "@/components/ui/combobox";
import {useEffect, useState} from "react"
import {toast} from "sonner"
import {useForm, type Resolver} from "react-hook-form"
import {zodResolver} from "@hookform/resolvers/zod"
import {z} from "zod"
import {Button} from "@/components/ui/button"
import {Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage,} from "@/components/ui/form"
import {Input} from "@/components/ui/input"
import {getStatusLabel} from "@/components/ui/status-badge"
import {Checkbox} from "@/components/ui/checkbox"

import {useRetrieveOrders} from '@/hooks/useRetrieveOrders.ts'
import {useRetrievePartTypes} from "@/hooks/useRetrievePartTypes.ts";
import {useRetrieveWorkOrders} from "@/hooks/useRetrieveWorkOrders.ts";
import {useRetrieveProcesses} from "@/hooks/useRetrieveProcesses.ts";
import {useRetrieveSteps} from "@/hooks/useRetrieveSteps.ts";
import {CATALOG_LIMIT} from "@/lib/api/list-limits";
import {schemas} from "@/lib/api/generated.ts";
import type {Schema} from "@/lib/api/types";
import {useRetrievePart, useCreatePart, useUpdatePart} from "@/hooks/parts";
import {Link, useParams} from "@tanstack/react-router";
import {ArrowLeft} from "lucide-react";
import { ReportButton } from "@/components/reports/ReportButton";
import {useRetrieveOrder} from "@/hooks/useRetrieveOrder.ts";
import {DocumentUploader} from "@/pages/editors/forms/DocumentUploader.tsx";
import {isFieldRequired} from "@/lib/zod-config";

// Use generated schema with extension for archived field (not in API schema)
const formSchema = schemas.PartsRequest.pick({
    ERP_id: true,
    order: true,
    part_type: true,
    step: true,
    work_order: true,
}).extend({
    // archived is a UI field, may not be in generated schema
    archived: z.boolean().default(false).optional(),
});

// Use strict OpenAPI request type instead of inferring from zodios passthrough schema
type FormValues = Pick<Schema<"PartsRequest">, "ERP_id" | "order" | "part_type" | "step" | "work_order"> & {
    archived?: boolean;
};

const required = {
    ERP_id: isFieldRequired(formSchema.shape.ERP_id),
    part_type: isFieldRequired(formSchema.shape.part_type),
    step: isFieldRequired(formSchema.shape.step),
};

export default function PartFormPage() {
    const params = useParams({strict: false});
    const mode = params.id ? 'edit' : 'create';
    const partId = params.id;

    // Fetch part data if in edit mode
    const {data: part} = useRetrievePart({params: {id: partId!}}, {enabled: mode === 'edit' && !!partId});

    const [search, setSearch] = useState("")
    const {data: orders} = useRetrieveOrders({
        search: search
    })
    const [partTypeSearch, setPartTypeSearch] = useState("")
    const {data: partTypes} = useRetrievePartTypes({
        search: partTypeSearch
    })

    const [workOrderSearch, setWorkOrderSearch] = useState("")
    const {data: workOrders} = useRetrieveWorkOrders({
        search: workOrderSearch,
    })

    const {data: selectedOrder} = useRetrieveOrder(part?.order ?? "", {
        enabled: !!part?.order,
    });

    const form = useForm<FormValues, any, FormValues>({
        resolver: zodResolver(formSchema) as Resolver<FormValues, any, FormValues>,
        defaultValues: {
            ERP_id: part?.ERP_id ?? "",
            order: part?.order ?? null,
            part_type: part?.part_type ?? "",
            step: part?.step ?? "",
            archived: part?.archived ?? false,
            work_order: part?.work_order ?? null,
        } as FormValues,
    })

    useEffect(() => {
        if (mode === "edit" && part) {
            form.reset({
                ERP_id: part.ERP_id ?? "",
                order: part.order ?? null,
                part_type: part.part_type ?? "",
                step: part.step ?? "",
                archived: part.archived ?? false,
                work_order: part.work_order ?? null,
            } as FormValues);
        }
    }, [mode, part, form]);

    const selectedPartType = form.watch("part_type")
    
    // Process selection for filtering steps (not submitted to API)
    const [selectedProcess, setSelectedProcess] = useState<string | undefined>(undefined)

    // `|| undefined`, not the raw value: on a fresh create form
    // form.watch("part_type") is '', and the Processes filter is declared
    // z.string().uuid().optional() -- so zodios rejected the call before it was
    // sent and the Process dropdown silently never loaded. (The Steps filter
    // below declares a plain string, so '' is harmless there.)
    const {data: processes} = useRetrieveProcesses({
        part_type: selectedPartType || undefined
    });

    const {data: steps} = useRetrieveSteps({
        part_type: selectedPartType,
        ...(selectedProcess ? { process: selectedProcess } : {}),
        // Whole: the step picker filters locally, so a step past the first page of 25
        // couldn't be found by typing either.
        limit: CATALOG_LIMIT,
    })
    
    // Auto-select process when editing and we have part data
    useEffect(() => {
        if (mode === "edit" && part?.process && processes?.results) {
            const processId = String(part.process);
            const matchingProcess = processes.results.find(p => p.id === processId);
            if (matchingProcess && selectedProcess !== processId) {
                setSelectedProcess(matchingProcess.id);
            }
        }
    }, [mode, part?.process, processes?.results, selectedProcess]);

    // Reset process selection when part type changes
    useEffect(() => {
        setSelectedProcess(undefined);
    }, [selectedPartType]);

    const createPart = useCreatePart({ handlesErrors: true });
    const updatePart = useUpdatePart({ handlesErrors: true });

    // A refusal aimed at one field ("INJ-… has an open disposition …") goes under that
    // field, where the change was made; the toast carries the sentence without the
    // field name the generic message would put in front of it.
    const FIELDS: (keyof FormValues)[] = ["ERP_id", "order", "part_type", "step", "work_order"];
    function showFieldRefusal(error: unknown): string | undefined {
        const body = apiErrorBody(error);
        for (const field of FIELDS) {
            const message = apiErrorField(body, field);
            if (message) {
                form.setError(field, { message });
                return message;
            }
        }
        return undefined;
    }

    function onSubmit(values: FormValues) {
        if (mode === "edit" && partId) {
            updatePart.mutate({
                id: partId, data: values,
            }, {
                onSuccess: () => {
                    toast.success("Part updated successfully!");
                }, onError: (error) => {
                    console.error("Failed to update part:", error);
                    toast.error(showFieldRefusal(error) ?? apiErrorMessage(error) ?? "Failed to update the part.");
                },
            });
        } else {
            createPart.mutate(values, {
                onSuccess: () => {
                    toast.success("Part created successfully!");
                    form.reset(); // optionally reset the form
                }, onError: (error) => {
                    console.error("Failed to create part:", error);
                    toast.error(showFieldRefusal(error) ?? apiErrorMessage(error) ?? "Failed to create the part.");
                },
            });
        }
    }

    return (<div className="mx-auto box-content max-w-3xl px-6 py-10">
            <Form {...form}>
                <Link to="/editor/parts"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Parts
                </Link>
                <div className="mb-8 flex items-start justify-between gap-4">
                    <div>
                        <h1 className="text-3xl font-bold">
                            {mode === "edit" ? "Edit part" : "New part"}
                        </h1>
                        <p className="text-muted-foreground">
                            {mode === "edit" ? `Update details for Part #${partId ?? ""}` : "Fill out the details below to create a new part."}
                        </p>
                    </div>
                    {mode === "edit" && partId && (
                        <ReportButton
                            reportType="part_id_label"
                            label="Part Label"
                            params={{ id: partId }}
                        />
                    )}
                </div>
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-8">

                    <FormField
                        control={form.control}
                        name="ERP_id"
                        render={({field}) => (<FormItem>
                            <FormLabel required={required.ERP_id}>ERP Id</FormLabel>
                            <FormControl>
                                <Input
                                    placeholder=""

                                    type=""
                                    {...field} />
                            </FormControl>
                            <FormDescription>The part's ID in your ERP</FormDescription>
                            <FormMessage/>
                        </FormItem>)}
                    />

                    {/* Read-only: a status is set by events and by the part's own actions
                        (scrap, hold, release, a lead's correction), each recording why. */}
                    {mode === "edit" && part && (
                        <div className="space-y-1">
                            <p className="text-sm font-medium">Status</p>
                            <p className="text-sm">{getStatusLabel(part.part_status ?? "")}</p>
                            <p className="text-[0.8rem] text-muted-foreground">
                                Changed by the work itself, or from Work Order Control (scrap, hold,
                                release, correct status).
                            </p>
                        </div>
                    )}
                    <FormField
                        control={form.control}
                        name="order"
                        render={({field}) => (<FormItem className="flex flex-col">
                            <FormLabel>Order</FormLabel>
                            <FormControl>
                                <Combobox
                                    className="w-[300px]"
                                    contentClassName="w-[300px]"
                                    value={field.value ?? null}
                                    onChange={(v) => v && form.setValue("order", v)}
                                    options={(orders?.results ?? []).map((o) => ({
                                        value: o.id, label: o.name,
                                        keywords: [o.customer_first_name ?? "", o.customer_last_name ?? ""],
                                    }))}
                                    onSearch={setSearch}
                                    totalCount={orders?.count}
                                    selectedLabel={selectedOrder?.name}
                                    placeholder="Select an order"
                                    searchPlaceholder="Search orders..."
                                    emptyText="No orders found."
                                />
                            </FormControl>
                            <FormMessage/>
                        </FormItem>)}
                    />

                    <FormField
                        control={form.control}
                        name="part_type"
                        render={({field}) => {
                            return (<FormItem className="flex flex-col">
                                <FormLabel required={required.part_type}>Part Type</FormLabel>
                                <FormControl>
                                    <Combobox
                                        className="w-[300px]"
                                        contentClassName="w-[300px]"
                                        value={field.value ?? null}
                                        onChange={(v) => v && form.setValue("part_type", v)}
                                        options={(partTypes?.results ?? []).map((pt) => ({ value: pt.id, label: pt.name }))}
                                        onSearch={setPartTypeSearch}
                                        selectedLabel={part?.part_type_name ?? undefined}
                                        placeholder="Select a part type"
                                        searchPlaceholder="Search part types..."
                                        emptyText="No part types found."
                                    />
                                </FormControl>
                                <FormMessage/>
                            </FormItem>)
                        }}
                    />

                    {/* Process Selector - For filtering steps only, not part of form data */}
                    <div className="flex flex-col space-y-2">
                        <FormLabel>Process (for filtering steps)</FormLabel>
                        <Combobox
                            className="w-[300px]"
                            contentClassName="w-[300px]"
                            value={selectedProcess ?? null}
                            onChange={(v) => setSelectedProcess(v ?? undefined)}
                            options={(processes?.results ?? []).map((p) => ({ value: p.id, label: p.name }))}
                            disabled={!selectedPartType}
                            placeholder={selectedPartType ? "Select a process to filter steps" : "Select part type first"}
                            searchPlaceholder="Search processes..."
                            emptyText="No processes found."
                        />
                        <FormDescription>
                            This helps filter the step choices. The process is determined automatically from the selected step.
                        </FormDescription>
                    </div>

                    <FormField
                        control={form.control}
                        name="step"
                        render={({field}) => (<FormItem className="flex flex-col">
                            <FormLabel required={required.step}>Step</FormLabel>
                            <FormControl>
                                <Combobox
                                    className="w-[300px]"
                                    contentClassName="w-[300px]"
                                    value={field.value ?? null}
                                    onChange={(v) => v && form.setValue("step", v)}
                                    options={(steps?.results ?? []).map((s) => ({ value: String(s.id), label: s.description || s.name }))}
                                    selectedLabel={part?.step_name ?? undefined}
                                    placeholder="Select a step"
                                    searchPlaceholder="Search steps..."
                                    emptyText="No steps found."
                                />
                            </FormControl>
                            <FormMessage/>
                        </FormItem>)}
                    />

                    <FormField
                        control={form.control}
                        name="work_order"
                        render={({field}) => {

                            return (<FormItem className="flex flex-col">
                                <FormLabel>Work Order</FormLabel>
                                <FormControl>
                                    <Combobox
                                        className="w-[300px]"
                                        contentClassName="w-[300px]"
                                        value={field.value ?? null}
                                        onChange={(v) => v && form.setValue("work_order", v)}
                                        options={(workOrders?.results ?? []).map((wo) => ({ value: wo.id, label: wo.ERP_id }))}
                                        onSearch={setWorkOrderSearch}
                                        totalCount={workOrders?.count}
                                        placeholder="Select a work order"
                                        searchPlaceholder="Search work orders..."
                                        emptyText="No work orders found."
                                    />
                                </FormControl>
                                <FormMessage/>
                            </FormItem>);
                        }}
                    />


                    {/* Archiving is for an existing record; a new one is never created archived. */}
                    {mode === "edit" && <FormField
                        control={form.control}
                        name="archived"
                        render={({field}) => (
                            <FormItem className="flex flex-row items-start space-x-3 space-y-0 rounded-md border p-4">
                                <FormControl>
                                    <Checkbox
                                        checked={field.value ?? false}
                                        onCheckedChange={field.onChange}
                                    />
                                </FormControl>
                                <div className="space-y-1 leading-none">
                                    <FormLabel>Archived</FormLabel>
                                    <FormDescription>Is this part currently archived</FormDescription>
                                    <FormMessage/>
                                </div>
                            </FormItem>)}
                    />}
                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/editor/parts">Cancel</Link>
                        </Button>
                        <Button type="submit" disabled={createPart.isPending || updatePart.isPending}>
                            {mode === "edit" ? "Save changes" : "Create part"}
                        </Button>
                    </div>
                </form>
            </Form>

            {mode === "edit" && partId && (
                <div className="py-6">
                    <h3 className="text-lg font-semibold">Attach Documents</h3>
                    <DocumentUploader objectId={partId} contentType="parts" title=""/>
                </div>)}
            {mode === "edit" && partId && (
                <div className="py-6">
                    <RecordHistoryCard endpoint="Parts" id={partId} model="parts" />
                </div>
            )}
        </div>
    )
}