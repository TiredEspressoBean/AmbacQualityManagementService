"use client";

import { Combobox } from "@/components/ui/combobox";
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { useForm, type Resolver } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import type { Schema } from "@/lib/api/types";
import { Link, useNavigate, useParams } from "@tanstack/react-router";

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
import { cn } from "@/lib/utils";
import { ArrowLeft, CalendarIcon } from "lucide-react";
import { format, parseISO } from "date-fns";

import { useRetrieveTrainingRecord } from "@/hooks/useRetrieveTrainingRecord";
import { useCreateTrainingRecord } from "@/hooks/useCreateTrainingRecord";
import { useUpdateTrainingRecord } from "@/hooks/useUpdateTrainingRecord";
import { useTrainingTypes } from "@/hooks/useTrainingTypes";
import { useRetrieveUsers } from "@/hooks/useRetrieveUsers";
import { schemas } from "@/lib/api/generated";
import { isFieldRequired } from "@/lib/zod-config";

// Use generated schema
const formSchema = schemas.TrainingRecordRequest.pick({
    user: true,
    training_type: true,
    completed_date: true,
    level: true,
    expires_date: true,
    trainer: true,
    notes: true,
});

type FormValues = Pick<Schema<"TrainingRecordRequest">, "user" | "training_type" | "completed_date" | "level" | "expires_date" | "trainer" | "notes">;

// Pre-compute required fields
const required = {
    user: isFieldRequired(formSchema.shape.user),
    training_type: isFieldRequired(formSchema.shape.training_type),
    completed_date: isFieldRequired(formSchema.shape.completed_date),
    level: isFieldRequired(formSchema.shape.level),
    expires_date: isFieldRequired(formSchema.shape.expires_date),
    trainer: isFieldRequired(formSchema.shape.trainer),
    notes: isFieldRequired(formSchema.shape.notes),
};

// Competency scale (mirrors CompetencyLevel on the backend).
const LEVEL_OPTIONS = [
    { value: 1, label: "Level 1 — Trainee", hint: "Supervised only" },
    { value: 2, label: "Level 2 — Assisted", hint: "Output still checked" },
    { value: 3, label: "Level 3 — Qualified", hint: "Independent, to standard" },
    { value: 4, label: "Level 4 — Expert", hint: "Can train / sign off others" },
] as const;

type UserLike = { id: number; username?: string | null; first_name?: string | null; last_name?: string | null };
const userOption = (u: UserLike) => ({
    value: String(u.id),
    label: u.first_name && u.last_name ? `${u.first_name} ${u.last_name}` : (u.username ?? `User #${u.id}`),
    ...(u.first_name && u.last_name && u.username ? { description: u.username } : {}),
});
/** A record's `*_info` block's display name, when it has one. */
const infoName = (info: unknown): string | undefined => {
    const i = info as { name?: string; full_name?: string; username?: string } | null | undefined;
    return i?.full_name || i?.name || i?.username || undefined;
};

export default function EditTrainingRecordFormPage() {
    const params = useParams({ strict: false });
    const navigate = useNavigate();
    const mode = params.id && params.id !== "new" ? "edit" : "create";
    const recordId = params.id !== "new" ? params.id : undefined;

    const [trainingTypeSearch, setTrainingTypeSearch] = useState("");
    const [userSearch, setUserSearch] = useState("");
    const [trainerSearch, setTrainerSearch] = useState("");
    // Why a recorded value is being corrected — the server asks for it when the
    // record's outcome, dates or who/what change (kept beside each change).
    const [editReason, setEditReason] = useState("");

    const { data: record, isLoading: isLoadingRecord } = useRetrieveTrainingRecord(recordId || "");

    const { data: trainingTypesData } = useTrainingTypes({
        search: trainingTypeSearch,
    });
    const trainingTypes = trainingTypesData?.results ?? [];

    // One query per picker: they shared one, keyed on `userSearch || trainerSearch`, so
    // once a trainee had been searched the trainer list showed the trainee's results
    // whatever was typed into it.
    const { data: usersData } = useRetrieveUsers({ search: userSearch });
    const users = usersData?.results ?? [];
    const { data: trainersData } = useRetrieveUsers({ search: trainerSearch });
    const trainers = trainersData?.results ?? [];

    const form = useForm<FormValues, any, FormValues>({
        resolver: zodResolver(formSchema) as Resolver<FormValues, any, FormValues>,
        // eslint-disable-next-line local/no-double-cast-via-unknown -- RHF defaultValues: required enum fields must start unset; cast needed to satisfy strict FormValues type
        defaultValues: {
            user: undefined,
            training_type: undefined,
            completed_date: "",
            // No default: the level is what the person is qualified to do (Level 3 lets
            // them work unsupervised), so it's chosen, never assumed.
            level: undefined,
            expires_date: null,
            trainer: null,
            notes: "",
        } as unknown as FormValues,
    });

    // Reset form when record data loads
    useEffect(() => {
        if (mode === "edit" && record) {
            form.reset({
                user: record.user ?? undefined,
                training_type: record.training_type ?? undefined,
                completed_date: record.completed_date ?? "",
                level: record.level ?? undefined,
                expires_date: record.expires_date ?? null,
                trainer: record.trainer ?? null,
                notes: record.notes ?? "",
            } as FormValues);
        }
    }, [mode, record, form]);

    const createRecord = useCreateTrainingRecord();
    const updateRecord = useUpdateTrainingRecord();

    // A completion-only training is done or not done: no level to choose. The record is
    // stored at Qualified (the model's default); it reads "Completed".
    const chosenTypeId = form.watch("training_type");
    const completionOnly = Boolean(
        trainingTypes.find((t) => String(t.id) === String(chosenTypeId))?.completion_only
        ?? (record && String(record.training_type) === String(chosenTypeId)
            ? (record.training_type_info as { completion_only?: boolean } | null)?.completion_only
            : false));

    function onSubmit(values: FormValues) {
        // A completion-only training has no level to choose: none is sent (the record
        // keeps what it has, a new one the default) — forcing 3 made editing an older
        // record "change" its level and demand an edit reason.
        if (!completionOnly && values.level == null) {
            form.setError("level", { message: "Choose the competency level." });
            return;
        }
        const submitData = {
            user: values.user,
            training_type: values.training_type,
            completed_date: values.completed_date,
            ...(completionOnly ? {} : { level: values.level }),
            // On edit a cleared field is sent as cleared (null / ""), not left out: left
            // out, a PATCH kept the old value — clearing the expiry never reached the
            // server, so it couldn't recalculate.
            expires_date: values.expires_date || (mode === "edit" ? null : undefined),
            trainer: values.trainer || (mode === "edit" ? null : undefined),
            notes: values.notes || (mode === "edit" ? "" : undefined),
            ...(mode === "edit" && editReason.trim() ? { edit_reason: editReason.trim() } : {}),
        };

        if (mode === "edit" && recordId) {
            updateRecord.mutate(
                { id: recordId, data: submitData },
                {
                    onSuccess: () => {
                        toast.success("Training record updated successfully!");
                        navigate({ to: "/quality/training/records" });
                    },
                    onError: (err) => {
                        console.error("Update failed:", err);
                        toast.error(apiErrorMessage(err) ?? "Failed to update training record.");
                    },
                }
            );
        } else {
            createRecord.mutate(submitData, {
                onSuccess: () => {
                    toast.success("Training record created successfully!");
                    navigate({ to: "/quality/training/records" });
                },
                onError: (err) => {
                    console.error("Creation failed:", err);
                    toast.error("Failed to create training record.");
                },
            });
        }
    }

    if (mode === "edit" && isLoadingRecord) {
        return <div className="mx-auto box-content max-w-3xl px-6 py-10 text-muted-foreground">Loading…</div>;
    }

    return (
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
            <div className="mb-8">
                <Link to="/quality/training/records"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Training records
                </Link>
                <h1 className="text-3xl font-bold">
                    {mode === "edit" ? "Edit training record" : "New training record"}
                </h1>
            </div>

            <Form {...form}>
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
                    {/* User (Trainee) */}
                    <FormField
                        control={form.control}
                        name="user"
                        render={({ field }) => (
                            <FormItem className="flex flex-col">
                                <FormLabel>Trainee {required.user && "*"}</FormLabel>
                                <FormControl>
                                    <Combobox
                                        value={field.value == null ? null : String(field.value)}
                                        onChange={(v) => v && field.onChange(Number(v))}
                                        options={users.map(userOption)}
                                        onSearch={setUserSearch}
                                        selectedLabel={infoName(record?.user_info)}
                                        placeholder="Select trainee"
                                        searchPlaceholder="Search users..."
                                        emptyText={userSearch ? "No users found." : "Type a name to search"}
                                    />
                                </FormControl>
                                <FormDescription>The person who completed the training</FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Training Type */}
                    <FormField
                        control={form.control}
                        name="training_type"
                        render={({ field }) => (
                            <FormItem className="flex flex-col">
                                <FormLabel>Training Type {required.training_type && "*"}</FormLabel>
                                <FormControl>
                                    <Combobox
                                        value={field.value || null}
                                        onChange={(v) => v && field.onChange(v)}
                                        options={trainingTypes.map((t) => ({ value: t.id, label: t.name }))}
                                        onSearch={setTrainingTypeSearch}
                                        selectedLabel={infoName(record?.training_type_info)}
                                        placeholder="Select training type"
                                        searchPlaceholder="Search training types..."
                                        emptyText="No training types found."
                                    />
                                </FormControl>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Completed Date */}
                    <FormField
                        control={form.control}
                        name="completed_date"
                        render={({ field }) => (
                            <FormItem className="flex flex-col">
                                <FormLabel>Completion Date {required.completed_date && "*"}</FormLabel>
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

                    {/* Competency Level */}
                    {completionOnly ? (
                        <p className="rounded-md border bg-muted/30 px-3 py-2 text-sm text-muted-foreground">
                            A completion-only training: this records that it was completed. There's no level to choose.
                        </p>
                    ) : (
                    <FormField
                        control={form.control}
                        name="level"
                        render={({ field }) => (
                            <FormItem className="flex flex-col">
                                <FormLabel>Competency Level *</FormLabel>
                                <Select
                                    // Empty until chosen: showing "3" made it look picked.
                                    value={field.value != null ? String(field.value) : ""}
                                    onValueChange={(v) => { if (v !== "") field.onChange(Number(v)); }}
                                >
                                    <FormControl>
                                        <SelectTrigger>
                                            <SelectValue placeholder="Select level" />
                                        </SelectTrigger>
                                    </FormControl>
                                    <SelectContent>
                                        {LEVEL_OPTIONS.map((opt) => (
                                            <SelectItem key={opt.value} value={String(opt.value)}>
                                                {opt.label} — <span className="text-muted-foreground">{opt.hint}</span>
                                            </SelectItem>
                                        ))}
                                    </SelectContent>
                                </Select>
                                <FormDescription>
                                    Assessed competency reached — Level 3 (Qualified) = works unsupervised.
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />
                    )}

                    {/* Expires Date */}
                    <FormField
                        control={form.control}
                        name="expires_date"
                        render={({ field }) => (
                            <FormItem className="flex flex-col">
                                <FormLabel>Expiration Date</FormLabel>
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
                                                {field.value ? format(parseISO(field.value), "PPP") : "From the training type's validity"}
                                                <CalendarIcon className="ml-auto h-4 w-4 opacity-50" />
                                            </Button>
                                        </FormControl>
                                    </PopoverTrigger>
                                    <PopoverContent className="w-auto p-0" align="start">
                                        <Calendar
                                            mode="single"
                                            selected={field.value ? parseISO(field.value) : undefined}
                                            onSelect={(date) => field.onChange(date ? format(date, "yyyy-MM-dd") : null)}
                                            initialFocus
                                        />
                                    </PopoverContent>
                                </Popover>
                                <FormDescription>
                                    Leave empty to use the training type's validity period (it never expires only if the type has none).
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Trainer */}
                    <FormField
                        control={form.control}
                        name="trainer"
                        render={({ field }) => (
                            <FormItem className="flex flex-col">
                                <FormLabel>Trainer</FormLabel>
                                <FormControl>
                                    <Combobox
                                        value={field.value == null ? null : String(field.value)}
                                        onChange={(v) => field.onChange(v === null ? null : Number(v))}
                                        options={trainers.map(userOption)}
                                        onSearch={setTrainerSearch}
                                        clearLabel="No trainer"
                                        selectedLabel={infoName(record?.trainer_info)}
                                        placeholder="Select trainer (optional)"
                                        searchPlaceholder="Search users..."
                                        emptyText={trainerSearch ? "No users found." : "Type a name to search"}
                                    />
                                </FormControl>
                                <FormDescription>Person who conducted the training</FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    {/* Notes */}
                    <FormField
                        control={form.control}
                        name="notes"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel>Notes</FormLabel>
                                <FormControl>
                                    <Textarea
                                        placeholder="Additional notes about the training..."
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
                                placeholder="e.g. The course was on the 30th, not the 1st" />
                            <p className="text-xs text-muted-foreground">Needed when the outcome, dates or who/what change; kept on the record.</p>
                        </div>
                    )}

                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/quality/training/records">Cancel</Link>
                        </Button>
                        <Button
                            type="submit"
                            disabled={createRecord.isPending || updateRecord.isPending}
                        >
                            {createRecord.isPending || updateRecord.isPending
                                ? "Saving..."
                                : mode === "edit"
                                ? "Save changes"
                                : "Record training"}
                        </Button>
                    </div>
                </form>
            </Form>
            {/* Who changed the record and when: a regulated record an auditor asks about. */}
            {mode === "edit" && recordId && (
                <div className="py-6">
                    <RecordHistoryCard endpoint="TrainingRecords" id={recordId} model="trainingrecord" />
                </div>
            )}
        </div>
    );
}
