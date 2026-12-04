"use client";

import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { RecordArchiveCard } from "@/components/data-management/RecordArchiveCard";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { Link, useNavigate, useParams } from "@tanstack/react-router";
import { ArrowLeft } from "lucide-react";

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
import { Switch } from "@/components/ui/switch";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Textarea } from "@/components/ui/textarea";

import { useRetrieveTrainingType } from "@/hooks/useRetrieveTrainingType";
import { useCreateTrainingType } from "@/hooks/useCreateTrainingType";
import { useUpdateTrainingType } from "@/hooks/useUpdateTrainingType";
import { useTrainingRequirements } from "@/hooks/useTrainingRequirements";
import { useCreateTrainingRequirement } from "@/hooks/useCreateTrainingRequirement";
import { useDeleteTrainingRequirement } from "@/hooks/useDeleteTrainingRequirement";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { schemas } from "@/lib/api/generated";
import { isFieldRequired } from "@/lib/zod-config";

// Use generated schema
const formSchema = schemas.TrainingTypeRequest.pick({
    name: true,
    description: true,
    validity_period_days: true,
    completion_only: true,
    complete_within_days: true,
});

type FormValues = z.infer<typeof formSchema>;

// Pre-compute required fields
const required = {
    name: isFieldRequired(formSchema.shape.name),
    description: isFieldRequired(formSchema.shape.description),
    validity_period_days: isFieldRequired(formSchema.shape.validity_period_days),
};

export default function EditTrainingTypeFormPage() {
    const params = useParams({ strict: false });
    const navigate = useNavigate();
    const mode = params.id && params.id !== "new" ? "edit" : "create";
    const typeId = params.id !== "new" ? params.id : undefined;

    const { data: trainingType, isLoading: isLoadingType } = useRetrieveTrainingType(typeId || "");

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema),
        defaultValues: {
            name: "",
            description: "",
            validity_period_days: null,
            completion_only: false,
            complete_within_days: null,
        },
    });

    // Reset form when data loads
    useEffect(() => {
        if (mode === "edit" && trainingType) {
            form.reset({
                name: trainingType.name ?? "",
                description: trainingType.description ?? "",
                validity_period_days: trainingType.validity_period_days ?? null,
                completion_only: trainingType.completion_only ?? false,
                complete_within_days: trainingType.complete_within_days ?? null,
            });
        }
    }, [mode, trainingType, form]);

    const createType = useCreateTrainingType();
    const updateType = useUpdateTrainingType();
    // On a new type, "Required of all staff" is made with it, once it has an id.
    const [allStaffOnCreate, setAllStaffOnCreate] = useState(false);
    const createRequirement = useCreateTrainingRequirement();

    // Requirements on the WORK (step / process / equipment) that completion-only would
    // lower to "any in-date record" — said on the form before it's switched on.
    const { data: reqData } = useTrainingRequirements(
        { queries: { training_type: typeId ?? "", limit: 200 } }, { enabled: Boolean(typeId) });
    const workRequirements = (reqData?.results ?? [])
        .filter((r) => r.step || r.process || r.equipment_type).length;

    function onSubmit(values: FormValues) {
        const submitData = {
            name: values.name,
            description: values.description || undefined,
            validity_period_days: values.validity_period_days || undefined,
            completion_only: values.completion_only ?? false,
            complete_within_days: values.complete_within_days ?? null,
        };

        if (mode === "edit" && typeId) {
            updateType.mutate(
                { id: typeId, data: submitData },
                {
                    onSuccess: () => {
                        toast.success("Training type updated successfully!");
                        navigate({ to: "/quality/training/types" });
                    },
                    onError: (err) => {
                        console.error("Update failed:", err);
                        toast.error("Failed to update training type.");
                    },
                }
            );
        } else {
            createType.mutate(submitData, {
                onSuccess: (created) => {
                    toast.success("Training type created successfully!");
                    const done = () => navigate({ to: "/quality/training/types" });
                    if (!allStaffOnCreate || !created?.id) { done(); return; }
                    createRequirement.mutateAsync(
                        { training_type: String(created.id), all_staff: true } as Parameters<typeof createRequirement.mutate>[0])
                        .then(() => toast.success("Now required of all staff"))
                        .catch(() => toast.error("Created, but couldn't make it required of all staff."))
                        .finally(done);
                },
                onError: (err) => {
                    console.error("Creation failed:", err);
                    toast.error("Failed to create training type.");
                },
            });
        }
    }

    if (mode === "edit" && isLoadingType) {
        return <div className="mx-auto box-content max-w-3xl px-6 py-10 text-muted-foreground">Loading…</div>;
    }

    return (
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
            <div className="mb-8">
                <Link to="/quality/training/types"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Training types
                </Link>
                <h1 className="text-3xl font-bold">
                    {mode === "edit" ? "Edit training type" : "New training type"}
                </h1>
            </div>

            <Form {...form}>
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
                    {/* Name */}
                    <FormField
                        control={form.control}
                        name="name"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Name {required.name && "*"}</FormLabel>
                                <FormControl>
                                    <Input placeholder="e.g., Blueprint Reading" {...field} />
                                </FormControl>
                                <FormDescription>
                                    Name of the training or qualification
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Description */}
                    <FormField
                        control={form.control}
                        name="description"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Description</FormLabel>
                                <FormControl>
                                    <Textarea
                                        placeholder="Describe what this training covers..."
                                        {...field}
                                        value={field.value ?? ""}
                                    />
                                </FormControl>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Validity Period */}
                    <FormField
                        control={form.control}
                        name="validity_period_days"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Validity Period (Days)</FormLabel>
                                <FormControl>
                                    <Input
                                        type="number"
                                        placeholder="365"
                                        {...field}
                                        value={field.value ?? ""}
                                        onChange={(e) => {
                                            const val = e.target.value;
                                            field.onChange(val ? parseInt(val, 10) : null);
                                        }}
                                    />
                                </FormControl>
                                <FormDescription>
                                    How many days the training is valid. Leave empty for training that never expires.
                                    Common values: 365 (1 year), 730 (2 years), 1095 (3 years).
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Completion-only */}
                    <FormField
                        control={form.control}
                        name="completion_only"
                        render={({ field }) => (
                            <FormItem className="flex items-center justify-between rounded-md border px-3 py-2">
                                <div>
                                    <FormLabel>Completion only</FormLabel>
                                    <FormDescription>
                                        Done or not done, with no competency level — e.g. a mandated awareness course.
                                        Records show Completed, and any in-date record meets a requirement for it.
                                    </FormDescription>
                                </div>
                                <FormControl>
                                    <Switch checked={field.value ?? false} onCheckedChange={field.onChange} />
                                </FormControl>
                            </FormItem>
                        )}
                    />
                    {form.watch("completion_only") && workRequirements > 0 && (
                        <p className="rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-sm text-foreground">
                            {workRequirements} step, process or equipment requirement{workRequirements === 1 ? "" : "s"} ask
                            {workRequirements === 1 ? "s" : ""} for this training. Any in-date record will satisfy the
                            steps that require it, whatever its level.
                        </p>
                    )}

                    {mode === "create" && (
                        <div className="flex items-center justify-between rounded-md border px-3 py-2">
                            <div className="text-sm">
                                <div className="font-medium">Required of all staff</div>
                                <div className="text-muted-foreground">
                                    Every active staff user must hold it, whatever their role.
                                </div>
                            </div>
                            <Switch aria-label="Required of all staff" checked={allStaffOnCreate}
                                    onCheckedChange={setAllStaffOnCreate} />
                        </div>
                    )}

                    {/* New-hire grace period */}
                    <FormField
                        control={form.control}
                        name="complete_within_days"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Days to complete after joining</FormLabel>
                                <FormControl>
                                    <Input
                                        type="number"
                                        min={0}
                                        placeholder="e.g. 30"
                                        {...field}
                                        value={field.value ?? ""}
                                        onChange={(e) => {
                                            const val = e.target.value;
                                            field.onChange(val ? parseInt(val, 10) : null);
                                        }}
                                    />
                                </FormControl>
                                <FormDescription>
                                    A new person isn't counted as missing this training until this many days after they
                                    joined. Leave empty for due from day one.
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/quality/training/types">Cancel</Link>
                        </Button>
                        <Button
                            type="submit"
                            disabled={createType.isPending || updateType.isPending}
                        >
                            {createType.isPending || updateType.isPending
                                ? "Saving..."
                                : mode === "edit"
                                ? "Save changes"
                                : "Create training type"}
                        </Button>
                    </div>
                </form>
            </Form>
            {mode === "edit" && typeId && (
                <div className="py-6">
                    <div className="space-y-6">{trainingType?.is_current_version !== false && <AllStaffRequirementCard trainingTypeId={typeId} />}<RecordHistoryCard endpoint="TrainingTypes" id={typeId} model="trainingtype" /><RecordArchiveCard endpoint="TrainingTypes" id={typeId} model="trainingtype" /></div>
                </div>
            )}
        </div>
    );
}

/** "Required of all staff": one all-staff TrainingRequirement for this training, on or off.
 *  Role requirements are set on Job Roles; this is the requirement on everyone. */
function AllStaffRequirementCard({ trainingTypeId }: { trainingTypeId: string }) {
    const perms = usePermissionSet();
    const { data } = useTrainingRequirements({ queries: { training_type: trainingTypeId, all_staff: true } });
    const create = useCreateTrainingRequirement();
    const remove = useDeleteTrainingRequirement();
    const existing = data?.results?.[0];
    const canEdit = perms.has(existing ? "delete_trainingrequirement" : "add_trainingrequirement");
    const busy = create.isPending || remove.isPending;

    const toggle = (on: boolean) => {
        if (on) {
            create.mutate({ training_type: trainingTypeId, all_staff: true } as Parameters<typeof create.mutate>[0], {
                onSuccess: () => toast.success("Now required of all staff"),
                onError: () => toast.error("Couldn't make it required of all staff."),
            });
        } else if (existing) {
            remove.mutate({ id: String(existing.id) }, {
                onSuccess: () => toast.success("No longer required of all staff"),
                onError: () => toast.error("Couldn't remove the all-staff requirement."),
            });
        }
    };

    return (
        <Card>
            <CardHeader><CardTitle className="text-base">Who must hold it</CardTitle></CardHeader>
            <CardContent className="flex items-center justify-between gap-4">
                <div className="text-sm">
                    <div className="font-medium">Required of all staff</div>
                    <div className="text-muted-foreground">
                        Every active staff user must hold it, whatever their role. Requirements for particular roles
                        are set on Job Roles.
                    </div>
                </div>
                <Switch aria-label="Required of all staff" checked={Boolean(existing)}
                        disabled={!canEdit || busy} onCheckedChange={toggle} />
            </CardContent>
        </Card>
    );
}
