"use client";

import { Combobox } from "@/components/ui/combobox";
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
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
import { Checkbox } from "@/components/ui/checkbox";
import { Link, useParams } from "@tanstack/react-router";
import { ArrowLeft } from "lucide-react";

import { useRetrieveErrorType } from "@/hooks/useRetrieveErrorType";
import { useCreateErrorType } from "@/hooks/useCreateErrorType";
import { useUpdateErrorType } from "@/hooks/useUpdateErrorType";
import { useRetrievePartTypes } from "@/hooks/useRetrievePartTypes";
import { schemas } from "@/lib/api/generated";
import { isFieldRequired } from "@/lib/zod-config";

// Use generated schema - error messages handled by global error map
const formSchema = schemas.QualityErrorsListRequest.pick({
    error_name: true,
    error_example: true,
    part_type: true,
    requires_3d_annotation: true,
}).extend({
    // Override part_type to be string (nullable and optional for flexible selection)
    part_type: z.string().nullable().optional(),
});

type FormValues = z.infer<typeof formSchema>;

// Pre-compute required fields for labels
const required = {
    error_name: isFieldRequired(formSchema.shape.error_name),
    error_example: isFieldRequired(formSchema.shape.error_example),
    part_type: isFieldRequired(formSchema.shape.part_type),
    requires_3d_annotation: isFieldRequired(formSchema.shape.requires_3d_annotation),
};

export default function ErrorTypeFormPage() {
    const params = useParams({ strict: false });
    const mode = params.id ? "edit" : "create";
    const errorTypeId = params.id;
    const [partTypeSearch, setPartTypeSearch] = useState("");

    const { data: errorType, isLoading: isLoadingErrorType } = useRetrieveErrorType(
        { params: { id: errorTypeId! } },
        { enabled: mode === "edit" && !!errorTypeId }
    );

    const { data: partTypes, isLoading: isLoadingPartTypes } = useRetrievePartTypes({
        search: partTypeSearch,
    });

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema),
        defaultValues: {
            error_name: "",
            error_example: "",
            part_type: undefined,
            requires_3d_annotation: false,
        },
    });

    // Reset form when errorType data loads
    useEffect(() => {
        if (mode === "edit" && errorType) {
            form.reset({
                error_name: errorType.error_name || "",
                error_example: errorType.error_example || "",
                part_type: errorType.part_type ?? undefined,
                requires_3d_annotation: errorType.requires_3d_annotation ?? false,
            });
        }
    }, [mode, errorType, form]);

    const createErrorType = useCreateErrorType();
    const updateErrorType = useUpdateErrorType();

    function onSubmit(values: FormValues) {
        // Clean up the data before sending
        const submitData = {
            error_name: values.error_name,
            error_example: values.error_example,
            part_type: values.part_type || null, // Convert undefined to null
            requires_3d_annotation: values.requires_3d_annotation,
        };

        if (mode === "edit" && errorTypeId) {
            updateErrorType.mutate(
                { id: errorTypeId, data: submitData },
                {
                    onSuccess: () => {
                        toast.success("Error type updated successfully!");
                    },
                    onError: (err) => {
                        console.error("Update failed:", err);
                        toast.error("Failed to update error type.");
                    },
                }
            );
        } else {
            createErrorType.mutate(submitData, {
                onSuccess: () => {
                    toast.success("Error type created successfully!");
                    form.reset();
                },
                onError: (err) => {
                    console.error("Creation failed:", err);
                    toast.error("Failed to create error type.");
                },
            });
        }
    }

    // Show loading state
    if (mode === "edit" && isLoadingErrorType) {
        return (
            <div className="mx-auto box-content max-w-3xl px-6 py-10">
                <div className="animate-pulse">
                    <div className="h-8 bg-muted rounded mb-4"></div>
                    <div className="h-4 bg-muted rounded mb-8"></div>
                    <div className="h-32 bg-muted rounded"></div>
                </div>
            </div>
        );
    }


    return (
        <div className="mx-auto box-content max-w-3xl px-6 py-10">
            <div className="mb-8">
                <Link to="/editor/error-types"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Error types
                </Link>
                <h1 className="text-3xl font-bold">
                    {mode === "edit" ? "Edit error type" : "New error type"}
                </h1>
                <p className="text-muted-foreground">
                    {mode === "edit"
                        ? "Update the error type information below"
                        : "Define a new quality error type that can occur during manufacturing"
                    }
                </p>
            </div>

            <Form {...form}>
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
                    <FormField
                        control={form.control}
                        name="error_name"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.error_name}>Error Name</FormLabel>
                                <FormControl>
                                    <Input
                                        placeholder="e.g. Surface Crack, Dimensional Out of Tolerance"
                                        {...field}
                                    />
                                </FormControl>
                                <FormDescription>
                                    A concise name that describes the type of error
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="error_example"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.error_example}>Error Example</FormLabel>
                                <FormControl>
                                    <Textarea
                                        placeholder="Describe what this error looks like, how to identify it, when it typically occurs..."
                                        className="min-h-[100px]"
                                        {...field}
                                    />
                                </FormControl>
                                <FormDescription>
                                    Detailed description to help operators identify this error type
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="part_type"
                        render={({ field }) => (
                            <FormItem className="flex flex-col">
                                <FormLabel required={required.part_type}>Part Type</FormLabel>
                                <FormControl>
                                    <Combobox
                                        value={field.value ?? null}
                                        onChange={(v) => field.onChange(v ?? undefined)}
                                        options={(partTypes?.results ?? []).map((pt) => ({ value: pt.id, label: pt.name }))}
                                        onSearch={setPartTypeSearch}
                                        loading={isLoadingPartTypes}
                                        clearLabel="No specific part type"
                                        selectedLabel={errorType?.part_type_name ?? undefined}
                                        placeholder="Select a part type (optional)"
                                        searchPlaceholder="Search part types..."
                                        emptyText="No part types found."
                                    />
                                </FormControl>
                                <FormDescription>
                                    Link this error to a specific part type, or leave blank for general errors
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="requires_3d_annotation"
                        render={({ field }) => (
                            <FormItem className="flex flex-row items-start space-x-3 space-y-0 rounded-md border p-4">
                                <FormControl>
                                    <Checkbox
                                        checked={field.value}
                                        onCheckedChange={field.onChange}
                                    />
                                </FormControl>
                                <div className="space-y-1 leading-none">
                                    <FormLabel>
                                        Requires 3D Annotation
                                    </FormLabel>
                                    <FormDescription>
                                        Enable this if defects of this type should be documented with 3D annotations on the part model
                                    </FormDescription>
                                </div>
                            </FormItem>
                        )}
                    />

                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/editor/error-types">Cancel</Link>
                        </Button>
                        <Button
                            type="submit"
                            disabled={createErrorType.isPending || updateErrorType.isPending}
                        >
                            {mode === "edit"
                                ? updateErrorType.isPending
                                    ? "Saving..."
                                    : "Save changes"
                                : createErrorType.isPending
                                    ? "Creating..."
                                    : "Create error type"}
                        </Button>
                    </div>
                </form>
            </Form>
            {mode === "edit" && errorTypeId && (
                <div className="py-6">
                    <div className="space-y-6"><RecordHistoryCard endpoint="Error-types" id={errorTypeId} model="qualityerrorslist" /><RecordArchiveCard endpoint="Error-types" id={errorTypeId} model="qualityerrorslist" /></div>
                </div>
            )}
        </div>
    );
}