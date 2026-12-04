"use client";

import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { RecordArchiveCard } from "@/components/data-management/RecordArchiveCard";
import { useEffect } from "react";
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

import { useRetrieveDocumentType } from "@/hooks/useRetrieveDocumentType";
import { useCreateDocumentType } from "@/hooks/useCreateDocumentType";
import { useUpdateDocumentType } from "@/hooks/useUpdateDocumentType";
import { schemas } from "@/lib/api/generated";
import { useRetrieveApprovalTemplates } from "@/hooks/useRetrieveApprovalTemplates";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { isFieldRequired } from "@/lib/zod-config";

// Use generated schema with custom regex for code field (frontend UX requirement)
const formSchema = schemas.DocumentTypeRequest.pick({
    name: true,
    code: true,
    description: true,
    requires_approval: true,
    approval_template: true,
    default_review_period_days: true,
    default_retention_days: true,
}).extend({
    // Add uppercase regex validation for code (not enforced by backend)
    code: z.string()
        .min(1)
        .max(20)
        .regex(/^[A-Z0-9_-]+$/, "Code must be uppercase letters, numbers, hyphens, or underscores"),
});

type FormValues = z.infer<typeof formSchema>;

const NO_TEMPLATE = "__default__";

// Pre-compute required fields for labels
const required = {
    name: isFieldRequired(formSchema.shape.name),
    code: isFieldRequired(formSchema.shape.code),
    description: isFieldRequired(formSchema.shape.description),
    requires_approval: isFieldRequired(formSchema.shape.requires_approval),
    default_review_period_days: isFieldRequired(formSchema.shape.default_review_period_days),
    default_retention_days: isFieldRequired(formSchema.shape.default_retention_days),
};

export default function DocumentTypeFormPage() {
    const params = useParams({ strict: false });
    const mode = params.id ? "edit" : "create";
    const documentTypeId = params.id;

    const { data: documentType, isLoading: isLoadingDocumentType } = useRetrieveDocumentType(
        { params: { id: documentTypeId! } },
        { enabled: mode === "edit" && !!documentTypeId }
    );

    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema),
        defaultValues: {
            name: "",
            code: "",
            description: "",
            requires_approval: true,
            approval_template: null,
            default_review_period_days: undefined,
            default_retention_days: undefined,
        },
    });

    // Reset form when documentType data loads
    useEffect(() => {
        if (mode === "edit" && documentType) {
            form.reset({
                name: documentType.name || "",
                code: documentType.code || "",
                description: documentType.description || "",
                requires_approval: documentType.requires_approval ?? true,
                approval_template: documentType.approval_template ?? null,
                default_review_period_days: documentType.default_review_period_days ?? undefined,
                default_retention_days: documentType.default_retention_days ?? undefined,
            });
        }
    }, [mode, documentType, form]);

    // The template a document of this type is routed through for approval.
    const { data: approvalTemplates } = useRetrieveApprovalTemplates({ limit: 200 });
    // Document-release templates only — another type's template would route a document
    // through rules meant for something else. The default is what "The default document
    // approval" already means, so it isn't listed twice.
    const templates = ((approvalTemplates as { results?: Array<{ id: string; template_name?: string; approval_type?: string; is_default?: boolean }> } | undefined)?.results ?? [])
        .filter((t) => t.approval_type === "DOCUMENT_RELEASE" && !t.is_default);
    const defaultTemplate = ((approvalTemplates as { results?: Array<{ id: string; template_name?: string; approval_type?: string; is_default?: boolean }> } | undefined)?.results ?? [])
        .find((t) => t.approval_type === "DOCUMENT_RELEASE" && t.is_default);

    const createDocumentType = useCreateDocumentType();
    const updateDocumentType = useUpdateDocumentType();

    function onSubmit(values: FormValues) {
        if (mode === "edit" && documentTypeId) {
            updateDocumentType.mutate(
                { id: documentTypeId, data: values },
                {
                    onSuccess: () => {
                        toast.success("Document type updated successfully!");
                    },
                    onError: (err) => {
                        console.error("Update failed:", err);
                        toast.error("Failed to update document type.");
                    },
                }
            );
        } else {
            createDocumentType.mutate(values, {
                onSuccess: () => {
                    toast.success("Document type created successfully!");
                    form.reset();
                },
                onError: (err) => {
                    console.error("Creation failed:", err);
                    toast.error("Failed to create document type.");
                },
            });
        }
    }

    if (mode === "edit" && isLoadingDocumentType) {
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
                <Link to="/editor/document-types"
                    className="mb-4 inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                    <ArrowLeft className="mr-1 h-4 w-4" /> Document types
                </Link>
                <h1 className="text-3xl font-bold">
                    {mode === "edit" ? "Edit document type" : "New document type"}
                </h1>
                <p className="text-muted-foreground">
                    {mode === "edit"
                        ? "Update the document type configuration"
                        : "Define a new document type category (e.g., SOP, Work Instruction, Drawing)"}
                </p>
            </div>

            <Form {...form}>
                <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
                    <FormField
                        control={form.control}
                        name="name"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.name}>Name</FormLabel>
                                <FormControl>
                                    <Input
                                        placeholder="e.g. Standard Operating Procedure"
                                        {...field}
                                    />
                                </FormControl>
                                <FormDescription>
                                    The full display name for this document type
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="code"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.code}>Code</FormLabel>
                                <FormControl>
                                    <Input
                                        placeholder="e.g. SOP, WI, DWG"
                                        {...field}
                                        onChange={(e) => field.onChange(e.target.value.toUpperCase())}
                                    />
                                </FormControl>
                                <FormDescription>
                                    Short code used in document IDs (uppercase, no spaces)
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <FormField
                        control={form.control}
                        name="description"
                        render={({ field }) => (
                            <FormItem>
                                <FormLabel required={required.description}>Description</FormLabel>
                                <FormControl>
                                    <Textarea
                                        placeholder="Describe what this document type is used for..."
                                        className="min-h-[100px]"
                                        {...field}
                                        value={field.value ?? ""}
                                    />
                                </FormControl>
                                <FormDescription>
                                    Optional description to help users understand when to use this type
                                </FormDescription>
                                <FormMessage />
                            </FormItem>
                        )}
                    />

                    <div className="grid grid-cols-2 gap-4">
                        <FormField
                            control={form.control}
                            name="default_review_period_days"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel required={required.default_review_period_days}>Review Period (days)</FormLabel>
                                    <FormControl>
                                        <Input
                                            type="number"
                                            placeholder="e.g. 365"
                                            {...field}
                                            value={field.value ?? ""}
                                            onChange={(e) => {
                                                const val = e.target.value;
                                                field.onChange(val === "" ? undefined : parseInt(val, 10));
                                            }}
                                        />
                                    </FormControl>
                                    <FormDescription>
                                        Days between required reviews
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />

                        <FormField
                            control={form.control}
                            name="default_retention_days"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel required={required.default_retention_days}>Retention Period (days)</FormLabel>
                                    <FormControl>
                                        <Input
                                            type="number"
                                            placeholder="e.g. 2555 (7 years)"
                                            {...field}
                                            value={field.value ?? ""}
                                            onChange={(e) => {
                                                const val = e.target.value;
                                                field.onChange(val === "" ? undefined : parseInt(val, 10));
                                            }}
                                        />
                                    </FormControl>
                                    <FormDescription>
                                        How long to retain documents
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />
                    </div>

                    <FormField
                        control={form.control}
                        name="requires_approval"
                        render={({ field }) => (
                            <FormItem className="flex flex-row items-start space-x-3 space-y-0 rounded-md border p-4">
                                <FormControl>
                                    <Checkbox
                                        checked={field.value ?? true}
                                        onCheckedChange={field.onChange}
                                    />
                                </FormControl>
                                <div className="space-y-1 leading-none">
                                    <FormLabel>Requires Approval</FormLabel>
                                    <FormDescription>
                                        Documents of this type must go through approval workflow before release
                                    </FormDescription>
                                </div>
                            </FormItem>
                        )}
                    />

                    {form.watch("requires_approval") && (
                        <FormField
                            control={form.control}
                            name="approval_template"
                            render={({ field }) => (
                                <FormItem>
                                    <FormLabel>Approval template</FormLabel>
                                    <Select value={field.value && String(field.value) !== String(defaultTemplate?.id) ? String(field.value) : NO_TEMPLATE}
                                            onValueChange={(v) => field.onChange(v === NO_TEMPLATE ? null : v)}>
                                        <FormControl>
                                            <SelectTrigger><SelectValue /></SelectTrigger>
                                        </FormControl>
                                        <SelectContent>
                                            <SelectItem value={NO_TEMPLATE}>
                                                The default document approval{defaultTemplate?.template_name ? ` (${defaultTemplate.template_name})` : ""}
                                            </SelectItem>
                                            {templates.map((t) => (
                                                <SelectItem key={t.id} value={String(t.id)}>{t.template_name || t.id}</SelectItem>
                                            ))}
                                        </SelectContent>
                                    </Select>
                                    <FormDescription>
                                        Who approves a document of this type, and how. Leave on the default to use the document approval template.
                                    </FormDescription>
                                    <FormMessage />
                                </FormItem>
                            )}
                        />
                    )}

                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" asChild>
                            <Link to="/editor/document-types">Cancel</Link>
                        </Button>
                        <Button
                            type="submit"
                            disabled={createDocumentType.isPending || updateDocumentType.isPending}
                        >
                            {mode === "edit"
                                ? updateDocumentType.isPending
                                    ? "Saving..."
                                    : "Save changes"
                                : createDocumentType.isPending
                                    ? "Creating..."
                                    : "Create document type"}
                        </Button>
                    </div>
                </form>
            </Form>
            {mode === "edit" && documentTypeId && (
                <div className="py-6">
                    <div className="space-y-6"><RecordHistoryCard endpoint="DocumentTypes" id={documentTypeId} model="documenttype" /><RecordArchiveCard endpoint="DocumentTypes" id={documentTypeId} model="documenttype" /></div>
                </div>
            )}
        </div>
    );
}
