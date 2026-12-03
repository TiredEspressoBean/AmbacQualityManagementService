"use client"
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";

import { Combobox } from "@/components/ui/combobox";
import { useEffect, useState } from "react"
import { toast } from "sonner"
import { useForm, type Resolver } from "react-hook-form"
import { zodResolver } from "@hookform/resolvers/zod"
import { z } from "zod"
import { format } from "date-fns"

import { cn } from "@/lib/utils"
import { Button } from "@/components/ui/button"
import {
    Form,
    FormControl,
    FormDescription,
    FormField,
    FormItem,
    FormLabel,
    FormMessage,
} from "@/components/ui/form"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { ArrowLeft, Calendar as CalendarIcon } from "lucide-react"
import { Calendar } from "@/components/ui/calendar"
import { Link, useParams } from "@tanstack/react-router"

import { useRetrieveOrders } from '@/hooks/useRetrieveOrders'
import { useRetrieveProcesses } from '@/hooks/useRetrieveProcesses'
import { useCreateWorkOrder } from '@/hooks/useCreateWorkOrder'
import { useUpdateWorkOrder } from '@/hooks/useUpdateWorkOrder'
import { useRetrieveWorkOrder } from '@/hooks/useRetrieveWorkOrder'
import { schemas } from '@/lib/api/generated'
import { apiErrorMessage } from '@/lib/api/describeApiError'
import type { Schema } from '@/lib/api/types'
import { DocumentUploader } from "@/pages/editors/forms/DocumentUploader.tsx";
import { isFieldRequired } from '@/lib/zod-config'
import { enumLabel, formatDateTime, parseDateOnly } from "@/lib/date-only";
import { usePermissionSet } from "@/hooks/useMyPermissions";

const WORKORDER_STATUS = schemas.WorkOrderStatusEnum.options

/** An order as "ORD-2026-0012 · name"; the name alone where it has no number. */
const orderLabel = (o: { name?: string | null; order_number?: string | null }) =>
    [o.order_number, o.name].filter(Boolean).join(" · ") || "Order"
const PRIORITY_OPTIONS = [1, 2, 3, 4] as const

// Use generated schema fields with custom date handling
const formSchema = schemas.WorkOrderRequest.pick({
    ERP_id: true,
    workorder_status: true,
    priority: true,
    notes: true,
    related_order: true,
    process: true,
}).extend({
    // related_order is optional — a work order need not be tied to a customer
    // order/deal/company. Empty string from the select is coerced to null on submit.
    related_order: z.string().optional(),
    // Handle date separately since form uses Date object
    // Required on create (the scheduler can't place an undated order; checked in
    // onSubmit, since the schema doesn't know the mode). Optional on edit, as on
    // the model. Never pre-filled with today: a save mustn't write a date nobody chose.
    expected_completion: z.date().optional(),
    // Why the priority changed — required by the server when an edit changes it.
    priority_reason: z.string().optional(),
    // Create only: how many units to start. Units on an existing order change through
    // Add parts, make-up or reduce on the work order, not here.
    units: z.coerce.number().int().min(0, "Can't be negative").optional(),
})

type FormValues = Omit<Schema<"WorkOrderRequest">, "expected_completion"> & {
    expected_completion?: Date
    related_order: string
    priority_reason?: string
    units?: number
}

const PRIORITY_LABEL: Record<number, string> = { 1: "Urgent", 2: "High", 3: "Normal", 4: "Low" }

// Pre-compute required fields for labels
const required = {
    ERP_id: isFieldRequired(formSchema.shape.ERP_id),
    workorder_status: isFieldRequired(formSchema.shape.workorder_status),
    priority: isFieldRequired(formSchema.shape.priority),
    notes: isFieldRequired(formSchema.shape.notes),
    related_order: false, // optional — a WO need not be tied to a customer order
    process: isFieldRequired(formSchema.shape.process),
}

export default function WorkOrderFormPage() {
    const params = useParams({ strict: false })
    const mode = params.id ? "edit" : "create"
    const workOrderId = params.id
    // Reprioritising an existing order is planning authority (user ruling 2026-11-12);
    // a new order sets its first priority freely.
    const { has } = usePermissionSet()
    const priorityLocked = mode === "edit" && !has("change_workorder_priority")

    const [search, setSearch] = useState("")
    const [processSearch, setProcessSearch] = useState("")
    const { data: orders } = useRetrieveOrders({ search })
    // Only processes new work may run: approved, in force, not a temporary change's version.
    const { data: processes } = useRetrieveProcesses({ search: processSearch, for_new_work: true })

    const { data: workOrder } = useRetrieveWorkOrder(workOrderId!, { enabled: mode === "edit" && !!workOrderId })

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema) as Resolver<FormValues>,
        // eslint-disable-next-line local/no-double-cast-via-unknown -- RHF defaultValues: required enum fields must start unset; cast needed to satisfy strict FormValues type
        defaultValues: {
            ERP_id: "",
            // A new work order starts Pending; the server refuses any other status on create.
            workorder_status: "PENDING",
            priority: undefined,
            notes: "",
            related_order: "",
            process: undefined,
            expected_completion: undefined,
        } as unknown as FormValues,
    })

    useEffect(() => {
        if (mode === "edit" && workOrder) {
            // eslint-disable-next-line local/no-double-cast-via-unknown -- RHF reset: workorder_status and priority are required enums; undefined is valid at runtime but not in strict FormValues
            form.reset({
                ERP_id: workOrder.ERP_id ?? "",
                workorder_status: workOrder.workorder_status,
                priority: workOrder.priority ?? undefined,
                notes: workOrder.notes ?? "",
                related_order: workOrder.related_order ?? "",
                process: workOrder.process ?? undefined,
                expected_completion: workOrder.expected_completion ? parseDateOnly(workOrder.expected_completion) : undefined,
            } as unknown as FormValues)
        }
    }, [mode, workOrder, form])

    // Edit mode: a changed priority needs a reason, shown only when it's changed.
    const watchedPriority = form.watch("priority")
    const priorityChanged = mode === "edit" && !!workOrder
        && watchedPriority != null && watchedPriority !== workOrder.priority

    const createWorkOrder = useCreateWorkOrder()
    const updateWorkOrder = useUpdateWorkOrder()

    function onSubmit(values: FormValues) {
        if (mode === "create" && !values.expected_completion) {
            form.setError("expected_completion", { message: "Pick the date this work order is due" })
            return
        }
        // expected_completion is a DateField (YYYY-MM-DD), not a datetime —
        // send a local date string, not a full ISO timestamp (which the API
        // rejects with "Date has wrong format").
        const d = values.expected_completion
        const expectedDate = d
            ? `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`
            : undefined
        const { units, ...rest } = values
        const payload = {
            ...rest,
            process: values.process || null,
            related_order: values.related_order || null,
            expected_completion: expectedDate,
        } as Schema<"WorkOrderRequest">

        if (mode === "edit" && workOrderId) {
            // A priority change has to say why (expediting is a call someone may be
            // asked to justify); the server refuses it otherwise.
            if (priorityChanged && !values.priority_reason?.trim()) {
                form.setError("priority_reason", { message: "Say why the priority is changing." })
                return
            }
            updateWorkOrder.mutate(
                { id: workOrderId, data: priorityChanged ? payload : { ...payload, priority_reason: undefined } },
                {
                    onSuccess: () => {
                        toast.success("Work order updated successfully!")
                        form.setValue("priority_reason", "")
                    },
                    onError: (err) => toast.error(apiErrorMessage(err) ?? "Failed to update the work order."),
                }
            )
        } else {
            if (units && !values.process) {
                form.setError("process", { message: "Pick the process the units will run." })
                return
            }
            createWorkOrder.mutate({ ...payload, priority_reason: undefined, quantity: units || 0 }, {
                onSuccess: () => {
                    toast.success("Work order created successfully!")
                    form.reset()
                },
                onError: (err) => toast.error(apiErrorMessage(err) ?? "Failed to create the work order."),
            })
        }
    }


    return (
        // The shared create-form shell: 768px of form, the gutter outside, a back link.
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
        <Form {...form}>
            <div className="mb-8">
                <Link to="/editor/work-orders"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Work orders
                </Link>
                <h1 className="text-3xl font-bold">
                    {mode === "edit" ? "Edit work order" : "New work order"}
                </h1>
            </div>
            <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-8">
                <div className="grid grid-cols-2 gap-4">
                    <FormField
                        control={form.control}
                        name="workorder_status"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel required={required.workorder_status}>Status</FormLabel>
                                {/* On an edit the server refuses a status change: holds, resumes
                                    and cancels have their own actions, and In progress /
                                    Completed follow the work. */}
                                <Select onValueChange={field.onChange} value={field.value ?? ""} disabled={mode === "edit"}>
                                    <FormControl>
                                        <SelectTrigger>
                                            <SelectValue placeholder="Select status"/>
                                        </SelectTrigger>
                                    </FormControl>
                                    <SelectContent>
                                        {(mode === "edit" ? WORKORDER_STATUS : (["PENDING"] as const)).map((status) => (
                                            <SelectItem key={status} value={status}>
                                                {enumLabel(status)}
                                            </SelectItem>
                                        ))}
                                    </SelectContent>
                                </Select>
                                <FormDescription>
                                    {mode === "edit"
                                        ? "Hold, resume or cancel from the work order's page; In progress and Completed follow the work."
                                        : "A new work order starts Pending. Hold, cancel or complete it from its page afterwards."}
                                </FormDescription>
                                <FormMessage/>
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="priority"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel required={required.priority}>Priority</FormLabel>
                                <Select onValueChange={(val) => field.onChange(parseInt(val, 10))} value={field.value?.toString() ?? ""}
                                    disabled={priorityLocked}>
                                    <FormControl>
                                        <SelectTrigger>
                                            <SelectValue placeholder="Select priority"/>
                                        </SelectTrigger>
                                    </FormControl>
                                    <SelectContent>
                                        {PRIORITY_OPTIONS.map((priority) => (
                                            <SelectItem key={priority} value={priority.toString()}>
                                                {priority === 1 ? "Urgent" : priority === 2 ? "High" : priority === 3 ? "Normal" : "Low"}
                                            </SelectItem>
                                        ))}
                                    </SelectContent>
                                </Select>
                                <FormDescription>
                                    Work order scheduling priority. Urgent jumps the queue — that's how a job is expedited.
                                    {priorityLocked && " Changing it is a planning call — ask a planner or production manager."}
                                </FormDescription>
                                <FormMessage/>
                            </FormItem>
                        )}
                    />
                </div>

                {priorityChanged && (
                    <FormField
                        control={form.control}
                        name="priority_reason"
                        render={({field}) => (
                            <FormItem>
                                <FormLabel required>
                                    Why change priority from {PRIORITY_LABEL[workOrder?.priority ?? 3]} to {PRIORITY_LABEL[watchedPriority ?? 3]}?
                                </FormLabel>
                                <FormControl>
                                    <Textarea
                                        placeholder="e.g. Customer line down — committed delivery moved up"
                                        {...field}
                                        value={field.value ?? ""}
                                    />
                                </FormControl>
                                <FormDescription>
                                    Recorded with the change, so the reason is on file when someone asks later.
                                </FormDescription>
                                <FormMessage/>
                            </FormItem>
                        )}
                    />
                )}

                {mode === "edit" && (workOrder?.priority_changes?.length ?? 0) > 0 && (
                    <div className="space-y-1 rounded-md border p-3 text-sm">
                        <p className="font-medium">Priority changes</p>
                        <ul className="space-y-1">
                            {workOrder!.priority_changes!.slice(0, 5).map((c, i) => (
                                <li key={i} className="text-muted-foreground">
                                    <span className="text-foreground">{c.from_priority} → {c.to_priority}</span>
                                    {" · "}{c.changed_by ?? "someone"}, {formatDateTime(c.changed_at)}
                                    <span className="block">“{c.reason}”</span>
                                </li>
                            ))}
                        </ul>
                    </div>
                )}

                <FormField
                    control={form.control}
                    name="ERP_id"
                    render={({field}) => (
                        <FormItem>
                            <FormLabel required={required.ERP_id}>ERP ID</FormLabel>
                            <FormControl>
                                <Input placeholder="Enter ERP ID" {...field} />
                            </FormControl>
                            <FormDescription>The ID of this work order in the ERP system</FormDescription>
                            <FormMessage/>
                        </FormItem>
                    )}
                />

                <FormField
                    control={form.control}
                    name="notes"
                    render={({field}) => (
                        <FormItem>
                            <FormLabel required={required.notes}>Notes</FormLabel>
                            <FormControl>
                                <Textarea placeholder="Optional notes" className="resize-none" {...field} value={field.value ?? ""} />
                            </FormControl>
                            <FormDescription>Short notes for this current work order</FormDescription>
                            <FormMessage/>
                        </FormItem>
                    )}
                />

                <FormField
                    control={form.control}
                    name="related_order"
                    render={({field}) => {
                        return (
                            <FormItem className="flex flex-col">
                                <FormLabel required={required.related_order}>Related Order</FormLabel>
                                <FormControl>
                                    <Combobox
                                        className="w-[300px]"
                                        value={field.value ?? null}
                                        onChange={(v) => v && form.setValue("related_order", v)}
                                        // "ORD-… · name": names alone ("ASSESS-004") don't say which order.
                                        options={(orders?.results ?? []).map((o) => ({ value: o.id, label: orderLabel(o) }))}
                                        onSearch={setSearch}
                                        selectedLabel={(() => {
                                            const info = workOrder?.related_order_info as
                                                { name?: string; order_number?: string } | null;
                                            return info ? orderLabel(info) : undefined;
                                        })()}
                                        placeholder="Select an order"
                                        searchPlaceholder="Search orders..."
                                        emptyText="No orders found."
                                    />
                                </FormControl>
                                <FormDescription>The customer order this work order is attached to</FormDescription>
                                <FormMessage/>
                            </FormItem>
                        )
                    }}
                />

                <FormField
                    control={form.control}
                    name="process"
                    render={({ field }) => {
                        return (
                            <FormItem className="flex flex-col">
                                <FormLabel required={required.process}>Process</FormLabel>
                                {mode === "edit" && workOrder?.process_locked ? (
                                    // Its units are on this routing: a bare swap would strand
                                    // them, so the server refuses it (process_locked).
                                    <>
                                        <p className="text-sm font-medium">{workOrder.process_info?.name ?? "—"}</p>
                                        <FormDescription>
                                            This work order has units on its routing. Change its routing
                                            through a process change, which moves its parts.
                                        </FormDescription>
                                    </>
                                ) : (
                                    <>
                                        <FormControl>
                                            <Combobox
                                                className="w-[300px]"
                                                value={field.value ?? null}
                                                onChange={(v) => form.setValue("process", v ?? undefined)}
                                                options={(processes?.results ?? []).map((p) => ({ value: p.id, label: p.name }))}
                                                onSearch={setProcessSearch}
                                                clearLabel="No process"
                                                selectedLabel={workOrder?.process_info?.name ?? undefined}
                                                placeholder="Select a process (optional)"
                                                searchPlaceholder="Search processes..."
                                                emptyText="No processes found."
                                            />
                                        </FormControl>
                                        <FormDescription>The manufacturing process this work order follows</FormDescription>
                                    </>
                                )}
                                <FormMessage />
                            </FormItem>
                        )
                    }}
                />

                {mode === "create" && (
                    <FormField
                        control={form.control}
                        name="units"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Quantity</FormLabel>
                                <FormControl>
                                    <Input type="number" min={0} step={1} className="w-[160px]" placeholder="0"
                                           {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormDescription>
                                    Units to start: this many are created at the process's first step. To
                                    change units later, use Add parts or make-up on the work order.
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />
                )}

                <FormField
                    control={form.control}
                    name="expected_completion"
                    render={({field}) => (
                        <FormItem className="flex flex-col">
                            <FormLabel required={mode === "create"}>Expected Completion Date</FormLabel>
                            <Popover>
                                <PopoverTrigger asChild>
                                    <FormControl>
                                        <Button
                                            variant="outline"
                                            className={cn(
                                                "w-[240px] pl-3 text-left font-normal",
                                                !field.value && "text-muted-foreground"
                                            )}
                                        >
                                            {field.value ? format(field.value, "PPP") : <span>Pick a date</span>}
                                            <CalendarIcon className="ml-auto h-4 w-4 opacity-50"/>
                                        </Button>
                                    </FormControl>
                                </PopoverTrigger>
                                <PopoverContent className="w-auto p-0" align="start">
                                    <Calendar
                                        mode="single"
                                        selected={field.value}
                                        onSelect={field.onChange}
                                        initialFocus
                                    />
                                </PopoverContent>
                            </Popover>
                            <FormDescription>Date this work order is expected to complete</FormDescription>
                            <FormMessage/>
                        </FormItem>
                    )}
                />

                <div className="flex justify-end gap-2">
                    <Button type="button" variant="outline" asChild>
                        <Link to="/editor/work-orders">Cancel</Link>
                    </Button>
                    <Button type="submit" disabled={createWorkOrder.isPending || updateWorkOrder.isPending}>
                        {mode === "edit" ? "Save changes" : "Create work order"}
                    </Button>
                </div>
            </form>
        </Form>

            {mode === "edit" && workOrderId && (
                <div className="max-w-3xl mx-auto py-6">
                    <h3 className="text-lg font-semibold">Attach Documents</h3>
                    <DocumentUploader objectId={workOrderId} contentType="workorder" title=""/>
                </div>)}
            {mode === "edit" && workOrderId && (
                <div className="max-w-3xl mx-auto py-6">
                    <RecordHistoryCard endpoint="WorkOrders" id={workOrderId} model="workorder" />
                </div>
            )}
        </div>
    )
}