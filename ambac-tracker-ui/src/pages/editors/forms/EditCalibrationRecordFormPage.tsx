"use client";

import { Combobox } from "@/components/ui/combobox";
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";
import { useForm, type Resolver } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { Link, useNavigate, useParams, useSearch } from "@tanstack/react-router";
import { enumLabel } from "@/lib/date-only";

import { Button } from "@/components/ui/button";
import {
    Form,
    FormControl,
    FormDescription,
    FormField,
    FormItem,
    FormLabel,
    FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Calendar } from "@/components/ui/calendar";
import { Checkbox } from "@/components/ui/checkbox";
import { cn } from "@/lib/utils";
import { ArrowLeft, CalendarIcon } from "lucide-react";
import { addDays, format, parseISO } from "date-fns";

import { ReportButton } from "@/components/reports/ReportButton";
import { useRetrieveCalibrationRecord } from "@/hooks/useRetrieveCalibrationRecord";
import { useCreateCalibrationRecord } from "@/hooks/useCreateCalibrationRecord";
import { useUpdateCalibrationRecord } from "@/hooks/useUpdateCalibrationRecord";
import { useRetrieveEquipments } from "@/hooks/useRetrieveEquipments";
import { schemas } from "@/lib/api/generated";
import type { Schema } from "@/lib/api/types";
import { isFieldRequired } from "@/lib/zod-config";

// Get enum options from schemas
const RESULT_OPTIONS = schemas.CalibrationRecordResultEnum.options;
const CALIBRATION_TYPE_OPTIONS = schemas.CalibrationTypeEnum.options;

// Use generated schema
const formSchema = schemas.CalibrationRecordRequest.pick({
    equipment: true,
    calibration_date: true,
    due_date: true,
    result: true,
    calibration_type: true,
    performed_by: true,
    external_lab: true,
    certificate_number: true,
    standards_used: true,
    as_found_in_tolerance: true,
    adjustments_made: true,
    notes: true,
});

type FormValues = Pick<
    Schema<"CalibrationRecordRequest">,
    | "equipment"
    | "calibration_date"
    | "due_date"
    | "result"
    | "calibration_type"
    | "performed_by"
    | "external_lab"
    | "certificate_number"
    | "standards_used"
    | "as_found_in_tolerance"
    | "adjustments_made"
    | "notes"
>;

// Pre-compute required fields
const required = {
    equipment: isFieldRequired(formSchema.shape.equipment),
    calibration_date: isFieldRequired(formSchema.shape.calibration_date),
    due_date: isFieldRequired(formSchema.shape.due_date),
    result: isFieldRequired(formSchema.shape.result),
    calibration_type: isFieldRequired(formSchema.shape.calibration_type),
};

export default function EditCalibrationRecordFormPage() {
    const params = useParams({ strict: false });
    const navigate = useNavigate();
    const mode = params.id && params.id !== "new" ? "edit" : "create";
    const recordId = params.id !== "new" ? params.id : undefined;
    // `?equipment=` (from the dashboard's overdue / due-soon rows) opens on that gauge.
    const presetEquipment = (useSearch({ strict: false }) as { equipment?: string }).equipment;

    const [equipmentSearch, setEquipmentSearch] = useState("");
    // Why a recorded value is being corrected — the server asks for it when the
    // record's outcome, dates or who/what change (kept beside each change).
    const [editReason, setEditReason] = useState("");

    const { data: record, isLoading: isLoadingRecord } = useRetrieveCalibrationRecord(recordId || "");

    // Only equipment that's calibrated (a CNC lathe or a press has no calibration).
    const { data: equipmentData } = useRetrieveEquipments(
        { search: equipmentSearch, requires_calibration: true },
    );
    const equipmentList = useMemo(() => equipmentData?.results ?? [], [equipmentData]);

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema) as Resolver<FormValues>,
        defaultValues: ({
            equipment: presetEquipment ?? "",
            calibration_date: "",
            due_date: "",
            // No default: the result returns a gauge to service (PASS) or takes it out
            // (FAIL), so it's asked, never assumed — a careless save recorded a pass.
            result: undefined,
            calibration_type: "SCHEDULED",
            performed_by: "",
            external_lab: "",
            certificate_number: "",
            standards_used: "",
            as_found_in_tolerance: null,
            adjustments_made: false,
            notes: "",
        }) as FormValues,
    });

    // Reset form when record data loads
    useEffect(() => {
        if (mode === "edit" && record) {
            form.reset({
                equipment: record.equipment ?? "",
                calibration_date: record.calibration_date ?? "",
                due_date: record.due_date ?? "",
                result: record.result ?? undefined,
                calibration_type: record.calibration_type ?? "SCHEDULED",
                performed_by: record.performed_by ?? "",
                external_lab: record.external_lab ?? "",
                certificate_number: record.certificate_number ?? "",
                standards_used: record.standards_used ?? "",
                as_found_in_tolerance: record.as_found_in_tolerance ?? null,
                adjustments_made: record.adjustments_made ?? false,
                notes: record.notes ?? "",
            });
        }
    }, [mode, record, form]);

    // Next due = calibration date + the gauge's interval, prefilled until the user sets
    // it themselves (then theirs stands).
    const watchedEquipment = form.watch("equipment");
    const watchedCalDate = form.watch("calibration_date");
    const autoDue = useRef<string | null>(null);
    useEffect(() => {
        if (mode === "edit") return;
        const eq = equipmentList.find((e: { id: string }) => e.id === watchedEquipment) as
            { calibration_interval_effective?: number | null } | undefined;
        const days = eq?.calibration_interval_effective;
        if (!days || !watchedCalDate) return;
        const current = form.getValues("due_date");
        if (current && current !== autoDue.current) return;   // set by hand
        const next = format(addDays(parseISO(watchedCalDate), days), "yyyy-MM-dd");
        autoDue.current = next;
        form.setValue("due_date", next, { shouldValidate: true });
    }, [mode, watchedEquipment, watchedCalDate, equipmentList, form]);

    const createRecord = useCreateCalibrationRecord();
    const updateRecord = useUpdateCalibrationRecord();

    function onSubmit(values: FormValues) {
        if (!values.result) {
            form.setError("result", { message: "Choose the result: pass, fail or limited." });
            return;
        }
        const submitData = {
            equipment: values.equipment,
            calibration_date: values.calibration_date,
            due_date: values.due_date,
            result: values.result || undefined,
            calibration_type: values.calibration_type || undefined,
            performed_by: values.performed_by || undefined,
            external_lab: values.external_lab || undefined,
            certificate_number: values.certificate_number || undefined,
            standards_used: values.standards_used || undefined,
            as_found_in_tolerance: values.as_found_in_tolerance,
            adjustments_made: values.adjustments_made,
            notes: values.notes || undefined,
            ...(mode === "edit" && editReason.trim() ? { edit_reason: editReason.trim() } : {}),
        };

        if (mode === "edit" && recordId) {
            updateRecord.mutate(
                { id: recordId, data: submitData },
                {
                    onSuccess: () => {
                        toast.success("Calibration record updated successfully!");
                        navigate({ to: "/quality/calibrations/records" });
                    },
                    onError: (err) => {
                        console.error("Update failed:", err);
                        toast.error(apiErrorMessage(err) ?? "Failed to update calibration record.");
                    },
                }
            );
        } else {
            createRecord.mutate(submitData, {
                onSuccess: () => {
                    toast.success("Calibration record created successfully!");
                    navigate({ to: "/quality/calibrations/records" });
                },
                onError: (err) => {
                    console.error("Creation failed:", err);
                    toast.error("Failed to create calibration record.");
                },
            });
        }
    }

    if (mode === "edit" && isLoadingRecord) {
        return <div className="mx-auto box-content max-w-3xl px-6 py-10 text-muted-foreground">Loading…</div>;
    }

    return (
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
            <Link to="/quality/calibrations/records"
                className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                <ArrowLeft className="mr-1 h-4 w-4" /> Calibration records
            </Link>
            <div className="mb-8 flex items-center justify-between gap-4">
                <h1 className="text-3xl font-bold">
                    {mode === "edit" ? "Edit calibration record" : "New calibration record"}
                </h1>
                {mode === "edit" && recordId && (
                    <ReportButton
                        reportType="calibration_certificate"
                        label="Calibration Cert"
                        params={{ id: recordId }}
                    />
                )}
            </div>

            <Form {...form}>
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
                    {/* Equipment */}
                    <FormField
                        control={form.control}
                        name="equipment"
                        render={({ field }) => (
                            <FormItem className="flex flex-col">
                                <FormLabel>Equipment {required.equipment && "*"}</FormLabel>
                                <FormControl>
                                    <Combobox
                                        value={field.value || null}
                                        onChange={(v) => v && field.onChange(v)}
                                        options={equipmentList.map((e: { id: string; name: string; serial_number?: string | null }) => ({
                                            value: e.id, label: e.name, ...(e.serial_number ? { description: e.serial_number } : {}),
                                        }))}
                                        onSearch={setEquipmentSearch}
                                        selectedLabel={(record?.equipment_info as { name?: string } | undefined)?.name}
                                        placeholder="Select equipment"
                                        searchPlaceholder="Search equipment..."
                                        emptyText="No equipment found."
                                    />
                                </FormControl>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <div className="grid grid-cols-2 gap-4">
                        {/* Calibration Date */}
                        <FormField
                            control={form.control}
                            name="calibration_date"
                            render={({ field }) => (
                                <FormItem className="flex flex-col">
                                    <FormLabel>Calibration Date {required.calibration_date && "*"}</FormLabel>
                                    <Popover>
                                        <PopoverTrigger asChild>
                                            <FormControl>
                                                <Button
                                                    variant="outline"
                                                    className={cn(
                                                        "pl-3 text-left font-normal",
                                                        !field.value && "text-muted-foreground"
                                                    )}
                                                >
                                                    {field.value ? format(parseISO(field.value), "PPP") : "Pick a date"}
                                                    <CalendarIcon className="ml-auto h-4 w-4 opacity-50" />
                                                </Button>
                                            </FormControl>
                                        </PopoverTrigger>
                                        <PopoverContent className="w-auto p-0" align="start">
                                            <Calendar
                                                mode="single"
                                                selected={field.value ? parseISO(field.value) : undefined}
                                                onSelect={(date) => field.onChange(date ? format(date, "yyyy-MM-dd") : "")}
                                                initialFocus
                                            />
                                        </PopoverContent>
                                    </Popover>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />

                        {/* Due Date */}
                        <FormField
                            control={form.control}
                            name="due_date"
                            render={({ field }) => (
                                <FormItem className="flex flex-col">
                                    <FormLabel>Next Due Date {required.due_date && "*"}</FormLabel>
                                    <Popover>
                                        <PopoverTrigger asChild>
                                            <FormControl>
                                                <Button
                                                    variant="outline"
                                                    className={cn(
                                                        "pl-3 text-left font-normal",
                                                        !field.value && "text-muted-foreground"
                                                    )}
                                                >
                                                    {field.value ? format(parseISO(field.value), "PPP") : "Pick a date"}
                                                    <CalendarIcon className="ml-auto h-4 w-4 opacity-50" />
                                                </Button>
                                            </FormControl>
                                        </PopoverTrigger>
                                        <PopoverContent className="w-auto p-0" align="start">
                                            <Calendar
                                                mode="single"
                                                selected={field.value ? parseISO(field.value) : undefined}
                                                onSelect={(date) => field.onChange(date ? format(date, "yyyy-MM-dd") : "")}
                                                initialFocus
                                            />
                                        </PopoverContent>
                                    </Popover>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />
                    </div>

                    <div className="grid grid-cols-2 gap-4">
                        {/* Result */}
                        <FormField
                            control={form.control}
                            name="result"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel>Result *</FormLabel>
                                    <Select key={field.value ?? "empty"} onValueChange={field.onChange} value={field.value ?? ""}>
                                        <FormControl>
                                            <SelectTrigger>
                                                <SelectValue placeholder="Select result" />
                                            </SelectTrigger>
                                        </FormControl>
                                        <SelectContent>
                                            {RESULT_OPTIONS.map((option: string) => (
                                                <SelectItem key={option} value={option}>
                                                    {enumLabel(option)}
                                                </SelectItem>
                                            ))}
                                        </SelectContent>
                                    </Select>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />

                        {/* Calibration Type */}
                        <FormField
                            control={form.control}
                            name="calibration_type"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel>Calibration Type</FormLabel>
                                    <Select key={field.value ?? "empty"} onValueChange={field.onChange} value={field.value ?? ""}>
                                        <FormControl>
                                            <SelectTrigger>
                                                <SelectValue placeholder="Select type" />
                                            </SelectTrigger>
                                        </FormControl>
                                        <SelectContent>
                                            {CALIBRATION_TYPE_OPTIONS.map((option) => (
                                                <SelectItem key={option} value={option}>
                                                    {enumLabel(option)}
                                                </SelectItem>
                                            ))}
                                        </SelectContent>
                                    </Select>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />
                    </div>

                    {/* Performed By */}
                    <FormField
                        control={form.control}
                        name="performed_by"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Performed By</FormLabel>
                                <FormControl>
                                    <Input placeholder="Name of person or lab" {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* External Lab */}
                    <FormField
                        control={form.control}
                        name="external_lab"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>External Lab</FormLabel>
                                <FormControl>
                                    <Input placeholder="External calibration lab name" {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormDescription>
                                    If calibration was performed by an external lab
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Certificate Number */}
                    <FormField
                        control={form.control}
                        name="certificate_number"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Certificate Number</FormLabel>
                                <FormControl>
                                    <Input placeholder="Calibration certificate number" {...field} value={field.value ?? ""} />
                                </FormControl>
                                <FormDescription>
                                    For traceability per ISO 9001
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Standards Used */}
                    <FormField
                        control={form.control}
                        name="standards_used"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Standards Used</FormLabel>
                                <FormControl>
                                    <Textarea
                                        placeholder="Reference standards with traceability info (e.g., NIST-traceable gauge blocks, cert #12345)"
                                        {...field}
                                        value={field.value ?? ""}
                                    />
                                </FormControl>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <div className="grid grid-cols-2 gap-4">
                        {/* As Found In Tolerance */}
                        <FormField
                            control={form.control}
                            name="as_found_in_tolerance"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel>As-Found Status</FormLabel>
                                    <Select
                                        onValueChange={(val) => field.onChange(val === "true" ? true : val === "false" ? false : null)}
                                        value={field.value === true ? "true" : field.value === false ? "false" : "not_recorded"}
                                    >
                                        <FormControl>
                                            <SelectTrigger>
                                                <SelectValue placeholder="Was equipment in tolerance?" />
                                            </SelectTrigger>
                                        </FormControl>
                                        <SelectContent>
                                            <SelectItem value="not_recorded">Not recorded</SelectItem>
                                            <SelectItem value="true">In tolerance</SelectItem>
                                            <SelectItem value="false">Out of tolerance</SelectItem>
                                        </SelectContent>
                                    </Select>
                                    <FormDescription>
                                        Equipment status before calibration
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />

                        {/* Adjustments Made */}
                        <FormField
                            control={form.control}
                            name="adjustments_made"
                            render={({ field }) => (
                                <FormItem className="flex flex-row items-start space-x-3 space-y-0 pt-8">
                                    <FormControl>
                                        <Checkbox
                                            checked={field.value ?? false}
                                            onCheckedChange={field.onChange}
                                        />
                                    </FormControl>
                                    <div className="space-y-1 leading-none">
                                        <FormLabel>Adjustments Made</FormLabel>
                                        <FormDescription>
                                            Equipment required adjustment
                                        </FormDescription>
                                    </div>
                                </FormItem>
                            )}
                        />
                    </div>

                    {/* Notes */}
                    <FormField
                        control={form.control}
                        name="notes"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Notes</FormLabel>
                                <FormControl>
                                    <Textarea
                                        placeholder="Additional notes..."
                                        {...field}
                                        value={field.value ?? ""}
                                    />
                                </FormControl>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {mode === "edit" && (
                        <div className="space-y-1.5">
                            <label htmlFor="edit-reason" className="text-sm font-medium">Reason for the correction</label>
                            <Textarea id="edit-reason" rows={2} value={editReason}
                                onChange={(e) => setEditReason(e.target.value)}
                                placeholder="e.g. Recorded FAIL by mistake; the as-left readings were in tolerance" />
                            <p className="text-xs text-muted-foreground">Needed when the outcome, dates or who/what change; kept on the record.</p>
                        </div>
                    )}

                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/quality/calibrations/records">Cancel</Link>
                        </Button>
                        <Button
                            type="submit"
                            disabled={createRecord.isPending || updateRecord.isPending}
                        >
                            {createRecord.isPending || updateRecord.isPending
                                ? "Saving..."
                                : mode === "edit"
                                ? "Save changes"
                                : "Record calibration"}
                        </Button>
                    </div>
                </form>
            </Form>
            {/* Who changed the record and when: a regulated record an auditor asks about. */}
            {mode === "edit" && recordId && (
                <div className="py-6">
                    <RecordHistoryCard endpoint="CalibrationRecords" id={recordId} model="calibrationrecord" />
                </div>
            )}
        </div>
    );
}
