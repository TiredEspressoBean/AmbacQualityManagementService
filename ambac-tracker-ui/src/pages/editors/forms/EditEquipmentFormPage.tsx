"use client";
import { LocationCombobox } from "@/components/locations/LocationCombobox";
import { enumLabel } from "@/lib/date-only";

import { Combobox } from "@/components/ui/combobox";
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { LifeTrackingSection } from "@/components/life-limits/LifeTrackingSection";
import { RecordArchiveCard } from "@/components/data-management/RecordArchiveCard";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";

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
import { Switch } from "@/components/ui/switch";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { Link, useParams } from "@tanstack/react-router";
import { ArrowLeft } from "lucide-react";

import { useRetrieveEquipment } from "@/hooks/useRetrieveEquipment";
import { useCreateEquipment } from "@/hooks/useCreateEquipment";
import { useUpdateEquipment } from "@/hooks/useUpdateEquipment";
import { useRetrieveEquipmentTypes } from "@/hooks/useRetrieveEquipmentTypes";
import { schemas } from "@/lib/api/generated";
import { isFieldRequired } from "@/lib/zod-config";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { MachineEligibilityTable } from "@/components/scheduling/MachineEligibilityTable";
import { ChangeoversTable } from "@/components/scheduling/ChangeoversTable";
import { EquipmentCalibrationHistory } from "@/components/equipment/EquipmentCalibrationHistory";
import { useShifts } from "@/hooks/useScheduling";
import { Checkbox } from "@/components/ui/checkbox";

const EQUIPMENT_STATUS_OPTIONS = schemas.EquipmentsStatusEnum.options;

// Use generated schema - error messages handled by global error map
const formSchema = schemas.EquipmentsRequest.pick({
    name: true,
    equipment_type: true,
    serial_number: true,
    manufacturer: true,
    model_number: true,
    location: true,
    status: true,
    is_schedulable: true,
    runs_unattended: true,
    batch_capacity: true,
    batch_mode: true,
    notes: true,
    calibration_interval_days: true,
    requires_calibration_override: true,
    operating_shifts: true,
});

type FormValues = z.infer<typeof formSchema>;

// Pre-compute required fields for labels
const required = {
    name: isFieldRequired(formSchema.shape.name),
    equipment_type: isFieldRequired(formSchema.shape.equipment_type),
    serial_number: isFieldRequired(formSchema.shape.serial_number),
    manufacturer: isFieldRequired(formSchema.shape.manufacturer),
    model_number: isFieldRequired(formSchema.shape.model_number),
    location: isFieldRequired(formSchema.shape.location),
    status: isFieldRequired(formSchema.shape.status),
    notes: isFieldRequired(formSchema.shape.notes),
};

export default function EquipmentFormPage() {
    const params = useParams({ strict: false });
    const mode = params.id ? "edit" : "create";
    const equipmentId = params.id;
    const [equipmentTypeSearch, setEquipmentTypeSearch] = useState("");

    const { data: equipment, isLoading: isLoadingEquipment } = useRetrieveEquipment(
        { params: { id: equipmentId! } },
        { enabled: mode === "edit" && !!equipmentId }
    );

    const { data: equipmentTypes, isLoading: isLoadingEquipmentTypes } = useRetrieveEquipmentTypes({
        search: equipmentTypeSearch,
    });

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema),
        defaultValues: {
            name: "",
            equipment_type: undefined,
            serial_number: "",
            manufacturer: "",
            model_number: "",
            location: null,
            // New equipment is in service unless said otherwise.
            status: "IN_SERVICE",
            is_schedulable: false,
            runs_unattended: null,
            batch_capacity: 1,
            batch_mode: "concurrent",
            notes: "",
            calibration_interval_days: null,
            requires_calibration_override: null,
            operating_shifts: [],
        },
    });

    // Reset form when equipment data loads
    useEffect(() => {
        if (mode === "edit" && equipment) {
            form.reset({
                name: equipment.name ?? "",
                equipment_type: equipment.equipment_type ?? undefined,
                serial_number: equipment.serial_number ?? "",
                manufacturer: equipment.manufacturer ?? "",
                model_number: equipment.model_number ?? "",
                location: equipment.location ?? null,
                status: equipment.status ?? undefined,
                is_schedulable: equipment.is_schedulable ?? false,
                runs_unattended: equipment.runs_unattended ?? null,
                batch_capacity: equipment.batch_capacity ?? 1,
                batch_mode: equipment.batch_mode ?? "concurrent",
                notes: equipment.notes ?? "",
                calibration_interval_days: equipment.calibration_interval_days ?? null,
                requires_calibration_override: equipment.requires_calibration_override ?? null,
                operating_shifts: equipment.operating_shifts ?? [],
            });
        }
    }, [mode, equipment, form]);

    const { data: shiftsPage } = useShifts();
    const shifts = (shiftsPage?.results ?? []) as Array<{ id: string; name: string }>;

    const createEquipment = useCreateEquipment();
    const updateEquipment = useUpdateEquipment();

    function onSubmit(values: FormValues) {
        const submitData = {
            name: values.name,
            equipment_type: values.equipment_type || null,
            serial_number: values.serial_number || undefined,
            manufacturer: values.manufacturer || undefined,
            model_number: values.model_number || undefined,
            location: values.location || null,
            status: values.status || undefined,
            is_schedulable: values.is_schedulable,
            runs_unattended: values.runs_unattended,
            batch_capacity: values.batch_capacity ?? 1,
            batch_mode: values.batch_mode || "concurrent",
            notes: values.notes || undefined,
            calibration_interval_days: values.calibration_interval_days ?? null,
            requires_calibration_override: values.requires_calibration_override ?? null,
            operating_shifts: values.operating_shifts ?? [],
        };

        if (mode === "edit" && equipmentId) {
            updateEquipment.mutate(
                { id: equipmentId, data: submitData },
                {
                    onSuccess: () => {
                        toast.success("Equipment updated successfully!");
                    },
                    onError: (err) => {
                        console.error("Update failed:", err);
                        toast.error("Failed to update equipment.");
                    },
                }
            );
        } else {
            createEquipment.mutate(submitData, {
                onSuccess: () => {
                    toast.success("Equipment created successfully!");
                    form.reset();
                },
                onError: (err) => {
                    console.error("Creation failed:", err);
                    toast.error("Failed to create equipment.");
                },
            });
        }
    }

    // Show loading state
    if (mode === "edit" && isLoadingEquipment) {
        return (
            <div className="max-w-3xl mx-auto py-10">
                <div className="animate-pulse">
                    <div className="h-8 bg-gray-200 rounded mb-4"></div>
                    <div className="h-4 bg-gray-200 rounded mb-8"></div>
                    <div className="h-32 bg-gray-200 rounded"></div>
                </div>
            </div>
        );
    }


    return (
        // box-content: the 768px (max-w-3xl) is the form's width, padding outside it,
        // the same as the part type form.
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
            <div className="mb-8">
                <Link to="/editor/equipment"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Equipment
                </Link>
                <h1 className="text-3xl font-bold">
                    {mode === "edit" ? "Edit Equipment" : "Create Equipment"}
                </h1>
                <p className="text-muted-foreground">
                    {mode === "edit"
                        ? "Update the equipment information below"
                        : "Add a new piece of equipment to the system"
                    }
                </p>
            </div>

            <Form {...form}>
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
                    <FormField
                        control={form.control}
                        name="name"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.name}>Equipment Name</FormLabel>
                                <FormControl>
                                    <Input
                                        placeholder="e.g. CNC Machine #1, Inspection Station A"
                                        {...field}
                                    />
                                </FormControl>
                                <FormDescription>
                                    A descriptive name for this piece of equipment
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="equipment_type"
                        render={({ field }) => (
                            <FormItem className="flex flex-col">
                                <FormLabel required={required.equipment_type}>Equipment Type</FormLabel>
                                <FormControl>
                                    <Combobox
                                        value={field.value ?? null}
                                        onChange={(v) => field.onChange(v ?? undefined)}
                                        options={(equipmentTypes?.results ?? []).map((et) => ({ value: et.id, label: et.name }))}
                                        onSearch={setEquipmentTypeSearch}
                                        loading={isLoadingEquipmentTypes}
                                        clearLabel="No specific equipment type"
                                        selectedLabel={equipment?.equipment_type_name ?? undefined}
                                        placeholder="Select an equipment type (optional)"
                                        searchPlaceholder="Search equipment types..."
                                        emptyText="No equipment types found."
                                    />
                                </FormControl>
                                <FormDescription>
                                    Categorize this equipment by type, or leave blank for general equipment
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
                        <FormField
                            control={form.control}
                            name="serial_number"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel required={required.serial_number}>Serial Number</FormLabel>
                                    <FormControl>
                                        <Input placeholder="e.g. SN-2024-001" {...field} value={field.value ?? ""} />
                                    </FormControl>
                                    <FormDescription>
                                        Unique serial number for this equipment
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />

                        <FormField
                            control={form.control}
                            name="manufacturer"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel required={required.manufacturer}>Manufacturer</FormLabel>
                                    <FormControl>
                                        <Input placeholder="e.g. Haas, Fanuc, Keyence" {...field} value={field.value ?? ""} />
                                    </FormControl>
                                    <FormDescription>
                                        Equipment manufacturer
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />

                        <FormField
                            control={form.control}
                            name="model_number"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel required={required.model_number}>Model Number</FormLabel>
                                    <FormControl>
                                        <Input placeholder="e.g. VF-2, M-20iA" {...field} value={field.value ?? ""} />
                                    </FormControl>
                                    <FormDescription>
                                        Model or part number
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />

                        <FormField
                            control={form.control}
                            name="location"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel required={required.location}>Location</FormLabel>
                                    <FormControl>
                                        <LocationCombobox value={field.value ?? null} onChange={field.onChange}
                                            placeholder="Pick a location" />
                                    </FormControl>
                                    <FormDescription>
                                        Where the machine is — one of your locations (a cell, a lab, the tool crib)
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />
                    </div>

                    <FormField
                        control={form.control}
                        name="status"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.status}>Status</FormLabel>
                                <Select
                                    value={field.value || ""}
                                    onValueChange={(value) => field.onChange(value || undefined)}
                                >
                                    <FormControl>
                                        <SelectTrigger>
                                            <SelectValue placeholder="Select equipment status" />
                                        </SelectTrigger>
                                    </FormControl>
                                    <SelectContent>
                                        {EQUIPMENT_STATUS_OPTIONS.map((status) => (
                                            <SelectItem key={status} value={status}>
                                                {enumLabel(status)}
                                            </SelectItem>
                                        ))}
                                    </SelectContent>
                                </Select>
                                <FormDescription>
                                    Current operational status of the equipment
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="is_schedulable"
                        render={({ field }) => (
                            <FormItem className="flex items-center justify-between rounded-md border p-3">
                                <div className="space-y-0.5 pr-4">
                                    <FormLabel>Schedulable resource</FormLabel>
                                    <FormDescription>
                                        When on, the scheduler reserves this asset as a finite resource
                                        (CNC, Keyence, CMM). Leave off for plentiful/handheld gear — it's
                                        still tracked on step executions, just never scheduled.
                                    </FormDescription>
                                </div>
                                <FormControl>
                                    <Switch checked={!!field.value} onCheckedChange={field.onChange} />
                                </FormControl>
                            </FormItem>
                        )}
                    />

                    {/* Calibration applies to any item — a gauge most of all — so it sits outside
                        the scheduling block (a gauge isn't a scheduled resource). */}
                    <div className="grid grid-cols-2 gap-4">
                        <FormField
                            control={form.control}
                            name="requires_calibration_override"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel>Requires calibration</FormLabel>
                                    <Select
                                        value={field.value === true ? "yes" : field.value === false ? "no" : "inherit"}
                                        onValueChange={(v) => field.onChange(v === "yes" ? true : v === "no" ? false : null)}
                                    >
                                        <FormControl>
                                            <SelectTrigger><SelectValue /></SelectTrigger>
                                        </FormControl>
                                        <SelectContent>
                                            <SelectItem value="inherit">Follow the equipment type</SelectItem>
                                            <SelectItem value="yes">Yes — this item is calibrated</SelectItem>
                                            <SelectItem value="no">No — not for this item</SelectItem>
                                        </SelectContent>
                                    </Select>
                                    <FormDescription>
                                        Overrides the type's setting for this one item.
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />

                        <FormField
                            control={form.control}
                            name="calibration_interval_days"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel>Calibration interval (days)</FormLabel>
                                    <FormControl>
                                        <Input type="number" min={1} placeholder="Type's default"
                                            value={field.value ?? ""}
                                            onChange={(e) => field.onChange(e.target.value === "" ? null : Number(e.target.value))} />
                                    </FormControl>
                                    <FormDescription>
                                        Blank uses the equipment type's default interval.
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />
                    </div>

                    {form.watch("is_schedulable") && (
                        <>
                            {shifts.length > 0 && (
                                <FormField
                                    control={form.control}
                                    name="operating_shifts"
                                    render={({ field }) => {
                                        const picked = new Set((field.value ?? []).map(String));
                                        return (
                                            <FormItem className="col-span-2">
                                                <FormLabel>Operating shifts</FormLabel>
                                                <div className="flex flex-wrap gap-4">
                                                    {shifts.map((sh) => (
                                                        <label key={sh.id} className="flex items-center gap-2 text-sm">
                                                            <Checkbox
                                                                checked={picked.has(String(sh.id))}
                                                                onCheckedChange={(c) => {
                                                                    const next = new Set(picked);
                                                                    if (c === true) next.add(String(sh.id)); else next.delete(String(sh.id));
                                                                    field.onChange([...next]);
                                                                }}
                                                            />
                                                            {sh.name}
                                                        </label>
                                                    ))}
                                                </div>
                                                <FormDescription>
                                                    The shifts this machine runs. None ticked follows the plant's shift calendar.
                                                </FormDescription>
                                                <FormMessage />
                                            </FormItem>
                                        );
                                    }}
                                />
                            )}

                            <FormField
                                control={form.control}
                                name="runs_unattended"
                                render={({ field }) => (
                                    <FormItem>
                                        <FormLabel>Lights-out (unattended running)</FormLabel>
                                        <Select
                                            value={field.value === true ? "on" : field.value === false ? "off" : "inherit"}
                                            onValueChange={(v) =>
                                                field.onChange(v === "on" ? true : v === "off" ? false : null)}
                                        >
                                            <FormControl>
                                                <SelectTrigger><SelectValue /></SelectTrigger>
                                            </FormControl>
                                            <SelectContent>
                                                <SelectItem value="inherit">Use facility default</SelectItem>
                                                <SelectItem value="on">Lights-out (runs 24/7)</SelectItem>
                                                <SelectItem value="off">Attended (on shift only)</SelectItem>
                                            </SelectContent>
                                        </Select>
                                        <FormDescription>
                                            Whether this machine keeps running between shifts. Lights-out lets a
                                            job span nights/weekends; Attended confines it to staffed shift hours.
                                            "Use facility default" follows the shop-wide setting in Scheduling
                                            settings.
                                        </FormDescription>
                                        <FormMessage />
                                    </FormItem>
                                )}
                            />

                            <FormField
                                control={form.control}
                                name="batch_capacity"
                                render={({ field }) => (
                                    <FormItem>
                                        <FormLabel>Batch capacity</FormLabel>
                                        <FormControl>
                                            <Input
                                                type="number"
                                                min={1}
                                                {...field}
                                                value={field.value ?? 1}
                                                onChange={(e) => field.onChange(parseInt(e.target.value) || 1)}
                                            />
                                        </FormControl>
                                        <FormDescription>
                                            How many jobs/parts this resource handles at once. 1 = a normal
                                            one-at-a-time machine; &gt;1 = a batch/process resource (furnace,
                                            plating tank, wash line).
                                        </FormDescription>
                                        <FormMessage />
                                    </FormItem>
                                )}
                            />

                            {(form.watch("batch_capacity") ?? 1) > 1 && (
                                <FormField
                                    control={form.control}
                                    name="batch_mode"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Batch mode</FormLabel>
                                            <Select
                                                key={field.value ?? "concurrent"}
                                                value={field.value ?? "concurrent"}
                                                onValueChange={field.onChange}
                                            >
                                                <FormControl>
                                                    <SelectTrigger className="w-full"><SelectValue /></SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    <SelectItem value="concurrent">Concurrent — up to N independent jobs at once (parallel stations)</SelectItem>
                                                    <SelectItem value="cycle">Cycle — one shared load at a time, N parts, fixed cycle time (furnace/oven)</SelectItem>
                                                </SelectContent>
                                            </Select>
                                            <FormDescription>
                                                Cycle: a job of N parts takes ceil(N / capacity) loads, each the
                                                full cycle time regardless of how full it is.
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />
                            )}
                        </>
                    )}

                    <FormField
                        control={form.control}
                        name="notes"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.notes}>Notes</FormLabel>
                                <FormControl>
                                    <Textarea
                                        placeholder="Additional notes about this equipment (calibration info, maintenance history, etc.)"
                                        className="min-h-[100px]"
                                        {...field}
                                        value={field.value ?? ""}
                                    />
                                </FormControl>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Cancel back to the list, beside the save (there was no way out). */}
                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/editor/equipment">Cancel</Link>
                        </Button>
                        <Button
                            type="submit"
                            disabled={createEquipment.isPending || updateEquipment.isPending}
                        >
                            {mode === "edit"
                                ? updateEquipment.isPending
                                    ? "Saving..."
                                    : "Save Changes"
                                : createEquipment.isPending
                                    ? "Creating..."
                                    : "Create Equipment"}
                        </Button>
                    </div>
                </form>
            </Form>

            {mode === "edit" && equipmentId && (
                <div className="mt-8 space-y-6">
                    <Card>
                        <CardHeader>
                            <CardTitle className="text-lg">Steps it can run</CardTitle>
                            <CardDescription>
                                The scheduler only places a step on machines listed for it. Moves to new
                                revisions of this machine.
                            </CardDescription>
                        </CardHeader>
                        <CardContent><MachineEligibilityTable owner={{ equipment: equipmentId }} /></CardContent>
                    </Card>
                    <Card>
                        <CardHeader>
                            <CardTitle className="text-lg">Changeovers</CardTitle>
                            <CardDescription>
                                Minutes to reconfigure this machine when it switches from one step to another.
                                Switching back the other way is its own row.
                            </CardDescription>
                        </CardHeader>
                        <CardContent><ChangeoversTable equipmentId={equipmentId} /></CardContent>
                    </Card>
                    <Card>
                        <CardHeader>
                            <CardTitle className="text-lg">Calibration</CardTitle>
                            <CardDescription>The latest calibrations recorded against this machine.</CardDescription>
                        </CardHeader>
                        <CardContent><EquipmentCalibrationHistory equipmentId={equipmentId} /></CardContent>
                    </Card>
                </div>
            )}
            {mode === "edit" && equipmentId && (
                <div className="max-w-3xl mx-auto py-6">
                    <div className="space-y-6">
                        {/* Tool / fixture life: reset after refurbishment, or extend. */}
                        <LifeTrackingSection contentType="tracker.equipments" objectId={equipmentId} />
                        <RecordHistoryCard endpoint="Equipment" id={equipmentId} model="equipments" /><RecordArchiveCard endpoint="Equipment" id={equipmentId} model="equipments" /></div>
                </div>
            )}
        </div>
    );
}
